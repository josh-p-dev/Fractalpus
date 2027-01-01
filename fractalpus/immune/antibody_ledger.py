"""Cross-shift failure antibody ledger for the Fractalpus immune loop.

Persists verified friction receipts as deterministic regression-guard
``AntibodyRecord`` entries stored atomically under
``<ops_dir>/immune/antibody_ledger.jsonl``. Repeated friction across shifts
reinforces ``hit_count`` and updates ``last_seen_utc`` rather than creating
duplicate records. Stale (expired) or superseded antibodies are excluded from
active guard evaluation.

Pure Python 3.10+ stdlib plus internal ``fractalpus`` modules.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.immune.antibody_freshness_gate import (
    AntibodyFreshnessReportV1,
    evaluate_antibody_freshness,
    evaluate_antibody_freshness_gate,
)
from fractalpus.immune.friction_harvester import VerifiedFriction
from fractalpus.immune.negative_ledger_antibodies import (
    normalize_root_cause_fingerprint,
    normalize_root_cause_text,
)
from fractalpus.rsi._io import (
    atomic_write_text,
    file_lock,
    read_jsonl_safe,
    sha256_canonical_json,
    utc_now_iso,
)

ANTIBODY_LEDGER_SCHEMA_VERSION = "1.0"
DEFAULT_ANTIBODY_FILENAME = "antibody_ledger.jsonl"
DEFAULT_ANTIBODY_TTL_DAYS = 90

# Secret & local-path hygiene patterns (Bucket-A safe).
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)(?:api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?[A-Za-z0-9_\-\./+=]{8,}['\"]?"),
)
_LOCAL_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b[A-Za-z]:\\(?:Users|Windows|Program Files)[^\s'\"`,;)\]}]*"),
    re.compile(r"/(?:Users|home)/[A-Za-z0-9._\-]+(?:/[^\s'\"`,;)\]}]*)*"),
)

__all__ = [
    "ANTIBODY_LEDGER_SCHEMA_VERSION",
    "DEFAULT_ANTIBODY_FILENAME",
    "DEFAULT_ANTIBODY_TTL_DAYS",
    "AntibodyEvaluationResult",
    "AntibodyGuardHit",
    "AntibodyRecord",
    "audit_antibody_freshness",
    "compute_antibody_fingerprint",
    "evaluate_against_antibodies",
    "load_antibodies",
    "mint_or_reinforce_antibodies",
    "redact_sensitive_text",
    "supersede_antibody",
]


def redact_sensitive_text(text: str) -> str:
    """Redact apparent secrets and absolute local host paths from raw snippets."""
    cleaned = str(text or "")
    for pat in _SECRET_PATTERNS:
        cleaned = pat.sub("[REDACTED_SECRET]", cleaned)
    for pat in _LOCAL_PATH_PATTERNS:
        cleaned = pat.sub("[REDACTED_PATH]", cleaned)
    return cleaned


def _parse_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    raw = str(ts).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _add_days_iso(base_iso: str, days: int) -> str:
    base = _parse_utc(base_iso) or datetime.now(timezone.utc)
    return (base + timedelta(days=max(1, int(days)))).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_antibody_fingerprint(
    *,
    title: str,
    symptom: str,
    file_scope: Sequence[str] = (),
) -> str:
    """Return a deterministic SHA-256 fingerprint for deduplicating antibodies."""
    norm_cause = normalize_root_cause_fingerprint(f"{title} {symptom}")
    norm_scope = sorted({str(p).replace("\\", "/").strip() for p in file_scope if str(p).strip()})
    return sha256_canonical_json(
        {
            "cause": norm_cause,
            "scope": norm_scope,
        }
    )[:24]


@dataclass(frozen=True)
class AntibodyRecord:
    """Persistent cross-shift regression-guard antibody derived from verified friction."""

    antibody_id: str
    fingerprint: str
    title: str
    symptom: str
    normalized_pattern: str
    file_scope: tuple[str, ...]
    severity: str
    tags: tuple[str, ...]
    hit_count: int
    first_seen_utc: str
    last_seen_utc: str
    source_friction_ids: tuple[str, ...]
    receipt_sha256: str
    reason: str
    expires_utc: str | None = None
    superseded_by: str | None = None
    schema_version: str = ANTIBODY_LEDGER_SCHEMA_VERSION

    def is_active(self, *, now_utc: str | None = None) -> bool:
        """Return True iff the antibody is neither superseded nor expired."""
        if self.superseded_by:
            return False
        if not self.expires_utc:
            return True
        now_dt = _parse_utc(now_utc) if now_utc else datetime.now(timezone.utc)
        exp_dt = _parse_utc(self.expires_utc)
        if now_dt is None or exp_dt is None:
            return True
        return exp_dt > now_dt

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "antibody_id": self.antibody_id,
            "fingerprint": self.fingerprint,
            "title": self.title,
            "symptom": self.symptom,
            "normalized_pattern": self.normalized_pattern,
            "file_scope": list(self.file_scope),
            "severity": self.severity,
            "tags": list(self.tags),
            "hit_count": int(self.hit_count),
            "first_seen_utc": self.first_seen_utc,
            "last_seen_utc": self.last_seen_utc,
            "source_friction_ids": list(self.source_friction_ids),
            "receipt_sha256": self.receipt_sha256,
            "reason": self.reason,
            "expires_utc": self.expires_utc,
            "superseded_by": self.superseded_by,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AntibodyRecord | None:
        antibody_id = str(data.get("antibody_id") or "").strip()
        fingerprint = str(data.get("fingerprint") or "").strip()
        if not antibody_id or not fingerprint:
            return None
        return cls(
            antibody_id=antibody_id,
            fingerprint=fingerprint,
            title=redact_sensitive_text(str(data.get("title") or "")),
            symptom=redact_sensitive_text(str(data.get("symptom") or "")),
            normalized_pattern=str(data.get("normalized_pattern") or ""),
            file_scope=tuple(str(p) for p in (data.get("file_scope") or ())),
            severity=str(data.get("severity") or "medium"),
            tags=tuple(str(t) for t in (data.get("tags") or ())),
            hit_count=max(1, int(data.get("hit_count") or 1)),
            first_seen_utc=str(data.get("first_seen_utc") or utc_now_iso()),
            last_seen_utc=str(data.get("last_seen_utc") or utc_now_iso()),
            source_friction_ids=tuple(str(f) for f in (data.get("source_friction_ids") or ())),
            receipt_sha256=str(data.get("receipt_sha256") or ""),
            reason=redact_sensitive_text(str(data.get("reason") or "verified_friction")),
            expires_utc=str(data["expires_utc"]) if data.get("expires_utc") else None,
            superseded_by=str(data["superseded_by"]) if data.get("superseded_by") else None,
            schema_version=str(data.get("schema_version") or ANTIBODY_LEDGER_SCHEMA_VERSION),
        )


@dataclass(frozen=True)
class AntibodyGuardHit:
    """A single regression-guard match against an active antibody."""

    antibody_id: str
    fingerprint: str
    severity: str
    hit_count: int
    match_reason: str
    confidence: float
    scoring_mode: str
    provenance_digest: str
    title: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "antibody_id": self.antibody_id,
            "fingerprint": self.fingerprint,
            "severity": self.severity,
            "hit_count": int(self.hit_count),
            "match_reason": self.match_reason,
            "confidence": round(float(self.confidence), 4),
            "scoring_mode": self.scoring_mode,
            "provenance_digest": self.provenance_digest,
            "title": self.title,
        }


@dataclass(frozen=True)
class AntibodyEvaluationResult:
    """Structured result of evaluating candidate text/friction against active antibodies."""

    checked_count: int
    hits: tuple[AntibodyGuardHit, ...] = field(default_factory=tuple)
    scoring_mode: str = "deterministic_s0"

    @property
    def matched(self) -> bool:
        return bool(self.hits)

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_count": int(self.checked_count),
            "matched": self.matched,
            "hit_count": len(self.hits),
            "scoring_mode": self.scoring_mode,
            "hits": [h.to_dict() for h in self.hits],
        }


def ledger_path_for_ops(ops_dir: Path | str) -> Path:
    """Return the canonical antibody ledger JSONL path under ``<ops_dir>/immune``."""
    return Path(ops_dir).resolve() / "immune" / DEFAULT_ANTIBODY_FILENAME


def _write_records_atomic(path: Path, records: Sequence[AntibodyRecord]) -> None:
    lines = [
        json.dumps(rec.to_dict(), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        for rec in records
    ]
    payload = ("\n".join(lines) + "\n") if lines else ""
    atomic_write_text(path, payload)


def load_antibodies(
    ops_dir: Path | str,
    *,
    active_only: bool = False,
    now_utc: str | None = None,
    enforce_freshness_gate: bool = False,
) -> list[AntibodyRecord]:
    """Load persisted antibodies from ``<ops_dir>/immune/antibody_ledger.jsonl``."""
    path = ledger_path_for_ops(ops_dir)
    records: list[AntibodyRecord] = []
    for raw in read_jsonl_safe(path):
        rec = AntibodyRecord.from_dict(raw)
        if rec is None:
            continue
        if enforce_freshness_gate:
            if not evaluate_antibody_freshness(rec, now_utc=now_utc).armed:
                continue
        elif active_only and not rec.is_active(now_utc=now_utc):
            continue
        records.append(rec)
    return records


def audit_antibody_freshness(
    ops_dir: Path | str,
    *,
    now_utc: str | None = None,
) -> AntibodyFreshnessReportV1:
    """Evaluate all persisted antibodies through the Reason+Expiry freshness gate."""
    records = load_antibodies(ops_dir, active_only=False)
    return evaluate_antibody_freshness_gate(records, now_utc=now_utc)


def mint_or_reinforce_antibodies(
    ops_dir: Path | str,
    frictions: Sequence[VerifiedFriction],
    *,
    ttl_days: int = DEFAULT_ANTIBODY_TTL_DAYS,
    now_utc: str | None = None,
) -> dict[str, Any]:
    """Mint new antibodies from verified frictions or reinforce existing ones.

    Returns a concise summary dict suitable for ``immune_report.json``.
    """
    path = ledger_path_for_ops(ops_dir)
    ts = now_utc or utc_now_iso()
    minted = 0
    reinforced = 0

    with file_lock(path):
        by_fp: dict[str, AntibodyRecord] = {}
        order: list[str] = []
        for existing in load_antibodies(ops_dir, active_only=False):
            by_fp[existing.fingerprint] = existing
            if existing.fingerprint not in order:
                order.append(existing.fingerprint)

        for friction in frictions:
            safe_title = redact_sensitive_text(friction.title)
            safe_symptom = redact_sensitive_text(friction.symptom)
            fp = compute_antibody_fingerprint(
                title=safe_title,
                symptom=safe_symptom,
                file_scope=friction.file_scope,
            )
            norm_pat = normalize_root_cause_text(f"{safe_title} {safe_symptom}")
            prev = by_fp.get(fp)
            if prev is not None and prev.is_active(now_utc=ts):
                seen_ids = list(prev.source_friction_ids)
                if friction.friction_id not in seen_ids:
                    seen_ids.append(friction.friction_id)
                merged_tags = sorted(set(prev.tags) | set(friction.tags))
                by_fp[fp] = AntibodyRecord(
                    antibody_id=prev.antibody_id,
                    fingerprint=prev.fingerprint,
                    title=prev.title,
                    symptom=prev.symptom,
                    normalized_pattern=prev.normalized_pattern,
                    file_scope=prev.file_scope,
                    severity=prev.severity,
                    tags=tuple(merged_tags),
                    hit_count=prev.hit_count + max(1, int(friction.recurrence_count or 1)),
                    first_seen_utc=prev.first_seen_utc,
                    last_seen_utc=ts,
                    source_friction_ids=tuple(seen_ids),
                    receipt_sha256=friction.receipt_sha256 or prev.receipt_sha256,
                    reason=prev.reason,
                    expires_utc=_add_days_iso(ts, ttl_days),
                    superseded_by=None,
                )
                reinforced += 1
            else:
                ab_id = f"ab-{fp[:12]}"
                by_fp[fp] = AntibodyRecord(
                    antibody_id=ab_id,
                    fingerprint=fp,
                    title=safe_title,
                    symptom=safe_symptom,
                    normalized_pattern=norm_pat,
                    file_scope=tuple(sorted({str(p).replace("\\", "/") for p in friction.file_scope})),
                    severity=str(friction.severity or "medium"),
                    tags=tuple(sorted({str(t) for t in friction.tags})),
                    hit_count=max(1, int(friction.recurrence_count or 1)),
                    first_seen_utc=ts,
                    last_seen_utc=ts,
                    source_friction_ids=(friction.friction_id,),
                    receipt_sha256=str(friction.receipt_sha256 or ""),
                    reason="verified_friction_receipt",
                    expires_utc=_add_days_iso(ts, ttl_days),
                    superseded_by=None,
                )
                if fp not in order:
                    order.append(fp)
                minted += 1

        all_records = [by_fp[fp] for fp in order if fp in by_fp]
        _write_records_atomic(path, all_records)

    active_count = sum(1 for rec in all_records if rec.is_active(now_utc=ts))
    return {
        "ledger_path": str(path),
        "minted": minted,
        "reinforced": reinforced,
        "total_records": len(all_records),
        "active_count": active_count,
    }


def supersede_antibody(
    ops_dir: Path | str,
    antibody_id: str,
    *,
    superseded_by: str,
    reason: str = "resolved",
) -> bool:
    """Mark an antibody as superseded so it is excluded from active guards."""
    path = ledger_path_for_ops(ops_dir)
    changed = False
    with file_lock(path):
        records = load_antibodies(ops_dir, active_only=False)
        updated: list[AntibodyRecord] = []
        for rec in records:
            if rec.antibody_id == antibody_id:
                updated.append(
                    AntibodyRecord(
                        antibody_id=rec.antibody_id,
                        fingerprint=rec.fingerprint,
                        title=rec.title,
                        symptom=rec.symptom,
                        normalized_pattern=rec.normalized_pattern,
                        file_scope=rec.file_scope,
                        severity=rec.severity,
                        tags=rec.tags,
                        hit_count=rec.hit_count,
                        first_seen_utc=rec.first_seen_utc,
                        last_seen_utc=rec.last_seen_utc,
                        source_friction_ids=rec.source_friction_ids,
                        receipt_sha256=rec.receipt_sha256,
                        reason=redact_sensitive_text(reason),
                        expires_utc=rec.expires_utc,
                        superseded_by=str(superseded_by).strip(),
                    )
                )
                changed = True
            else:
                updated.append(rec)
        if changed:
            _write_records_atomic(path, updated)
    return changed


def evaluate_against_antibodies(
    ops_dir: Path | str,
    *,
    title: str = "",
    symptom: str = "",
    file_scope: Sequence[str] = (),
    now_utc: str | None = None,
    enforce_freshness_gate: bool = False,
    jev_hook: Callable[[AntibodyRecord, str, tuple[str, ...]], float | None] | None = None,
) -> AntibodyEvaluationResult:
    """Match a candidate friction/event against active antibodies.

    Uses deterministic S0 matching (fingerprint equality and normalized pattern
    token overlap) plus an optional ``jev_hook`` S1 scorer when supplied.
    """
    active = load_antibodies(
        ops_dir,
        active_only=True,
        now_utc=now_utc,
        enforce_freshness_gate=enforce_freshness_gate,
    )
    safe_title = redact_sensitive_text(title)
    safe_symptom = redact_sensitive_text(symptom)
    cand_scope = tuple(sorted({str(p).replace("\\", "/").strip() for p in file_scope if str(p).strip()}))
    cand_fp = compute_antibody_fingerprint(
        title=safe_title,
        symptom=safe_symptom,
        file_scope=cand_scope,
    )
    cand_norm = normalize_root_cause_text(f"{safe_title} {safe_symptom}")
    cand_tokens = {tok for tok in cand_norm.split() if len(tok) >= 3}

    hits: list[AntibodyGuardHit] = []
    used_jev = False

    for rec in active:
        match_reason = ""
        confidence = 0.0
        scoring_mode = "deterministic_s0"

        if rec.fingerprint == cand_fp:
            match_reason = "exact_fingerprint"
            confidence = 1.0
        else:
            rec_tokens = {tok for tok in rec.normalized_pattern.split() if len(tok) >= 3}
            if rec_tokens and cand_tokens:
                overlap = rec_tokens & cand_tokens
                jaccard = len(overlap) / len(rec_tokens | cand_tokens)
                if jaccard >= 0.5:
                    match_reason = f"pattern_overlap:{jaccard:.2f}"
                    confidence = min(0.95, 0.5 + jaccard * 0.45)

        if jev_hook is not None and not match_reason:
            try:
                jev_score = jev_hook(rec, cand_norm, cand_scope)
            except (OSError, RuntimeError, ValueError, TypeError):
                jev_score = None
            if isinstance(jev_score, (int, float)) and float(jev_score) >= 0.7:
                match_reason = "hosted_jev_semantic"
                confidence = min(1.0, float(jev_score))
                scoring_mode = "hosted_jev_live"
                used_jev = True

        if match_reason:
            digest = sha256_canonical_json(
                {
                    "antibody_id": rec.antibody_id,
                    "fingerprint": rec.fingerprint,
                    "candidate_fp": cand_fp,
                    "match_reason": match_reason,
                    "receipt_sha256": rec.receipt_sha256,
                }
            )[:16]
            hits.append(
                AntibodyGuardHit(
                    antibody_id=rec.antibody_id,
                    fingerprint=rec.fingerprint,
                    severity=rec.severity,
                    hit_count=rec.hit_count,
                    match_reason=match_reason,
                    confidence=confidence,
                    scoring_mode=scoring_mode,
                    provenance_digest=digest,
                    title=rec.title,
                )
            )

    return AntibodyEvaluationResult(
        checked_count=len(active),
        hits=tuple(hits),
        scoring_mode="hosted_jev_live" if used_jev else "deterministic_s0",
    )
