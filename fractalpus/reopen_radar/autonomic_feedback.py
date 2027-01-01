"""Autonomic Feedback Loop for Reopen Radar & Epistemic Graveyard Scars.

Composes:
- :mod:`fractalpus.reopen_radar.models`
- :mod:`fractalpus.reopen_radar.registry`
- :mod:`fractalpus.reopen_radar.trigger_evaluator`
- :mod:`fractalpus.graveyard_cells.scar_store`
- :mod:`fractalpus.graveyard_cells.file_lock`

Ingests real repo signals (Reopen Radar store, wave telemetry, `.ops/graveyard.jsonl`,
`.ops/rsi/*.json[l]`, `.ops/epistemic_memory/*.jsonl`, optional friction receipts/logs,
and read-only `git log` revert/fix recurrence signals), computes real multi-wave
compounding metrics with zero synthetic fallbacks, scrubs Bucket-A private paths and
secrets, and emits deduplicated, receipt-backed epistemic scars with explicit TTLs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from fractalpus.graveyard_cells.file_lock import (
    VALID_GRAVEYARD_SOURCES,
    VALID_SEVERITIES,
    _parse_iso_utc,
)
from fractalpus.graveyard_cells.scar_store import (
    compute_scar_fingerprint,
    derive_scar_id,
    record_graveyard_scar,
    resolve_graveyard_path,
)
from fractalpus.reopen_radar.graveyard_wisdom_pipeline import (
    DEFAULT_WISDOM_CARDS_REL,
    GraveyardWisdomCard,
    format_wisdom_cards_for_cone,
    load_wisdom_cards,
    save_wisdom_cards,
    synthesize_wisdom_cards,
)
from fractalpus.reopen_radar.models import DEFAULT_STORE_REL, utc_now_iso
from fractalpus.reopen_radar.registry import ReopenRadarRegistry
from fractalpus.reopen_radar.trigger_evaluator import evaluate_wave_telemetry
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

VALID_PROVENANCES: frozenset[str] = frozenset({"live_verified", "unit_verified"})
VALID_TRENDS: frozenset[str] = frozenset(
    {"improving", "regressing", "flat", "insufficient_data"}
)

_SHA256_64_RE = re.compile(r"^(?:sha256:)?([0-9a-fA-F]{64})$")

# Bucket-A privacy scrubbing patterns
_WIN_USER_PATH_RE = re.compile(
    r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"'`<>|]+(?:[\\/]+[^\s\"'`<>|]*)*",
    re.IGNORECASE,
)
_POSIX_USER_PATH_RE = re.compile(
    r"(?:/Users/|/home/)[^/\s\"'`<>|]+(?:/[^\s\"'`<>|]*)*"
)
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:ghp_[A-Za-z0-9_]+|gho_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]{8,})\b"
)
_BEARER_SECRET_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"\b([A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD))\s*([:=])\s*([^\s,;\"'`]+)",
    re.IGNORECASE,
)

_INACTIVE_GRAVEYARD_STATUSES: frozenset[str] = frozenset(
    {"resolved", "closed", "superseded", "inactive", "archived_resolved", "fixed"}
)
_GIT_REVERT_FIX_RE = re.compile(
    r"\b(revert|fix|hotfix|regression|rollback)\b", re.IGNORECASE
)


def scrub_private_text(text: str) -> str:
    """Scrub local user paths and secret-looking tokens (Bucket-A privacy rail)."""
    if not text:
        return ""
    scrubbed = str(text)
    scrubbed = _WIN_USER_PATH_RE.sub("<REDACTED_USER_PATH>", scrubbed)
    scrubbed = _POSIX_USER_PATH_RE.sub("<REDACTED_USER_PATH>", scrubbed)
    scrubbed = _BEARER_SECRET_RE.sub("Bearer <REDACTED_SECRET>", scrubbed)
    scrubbed = _SECRET_TOKEN_RE.sub("<REDACTED_SECRET>", scrubbed)
    scrubbed = _KV_SECRET_RE.sub(r"\1\2<REDACTED_SECRET>", scrubbed)
    return scrubbed


def _compute_command_receipt_sha256(
    *,
    command: str,
    exit_code: int,
    stdout_excerpt: str,
    stderr_excerpt: str,
    evidence_path: str,
) -> str:
    canonical = {
        "command": command,
        "exit_code": exit_code,
        "stdout_excerpt": stdout_excerpt,
        "stderr_excerpt": stderr_excerpt,
        "evidence_path": evidence_path,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class CommandReceipt:
    """Verifiable command execution receipt with deterministic SHA-256 digest."""

    command: str
    exit_code: int
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    evidence_path: str = ""
    sha256: str = ""
    recorded_at_utc: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.command, str) or not self.command.strip():
            raise ValueError("CommandReceipt.command must be a non-empty string.")
        if isinstance(self.exit_code, bool) or not isinstance(self.exit_code, int):
            raise TypeError(
                f"CommandReceipt.exit_code must be an int (not bool), got {type(self.exit_code).__name__}."
            )
        cmd = self.command.strip()
        stdout = str(self.stdout_excerpt or "")
        stderr = str(self.stderr_excerpt or "")
        ev_path = str(self.evidence_path or "").strip()

        raw_sha = str(self.sha256 or "").strip()
        if raw_sha:
            m = _SHA256_64_RE.match(raw_sha)
            if not m:
                raise ValueError(
                    f"CommandReceipt.sha256 must be a 64-hex SHA-256 digest, got {raw_sha!r}."
                )
            eff_sha = m.group(1).lower()
        else:
            eff_sha = _compute_command_receipt_sha256(
                command=cmd,
                exit_code=self.exit_code,
                stdout_excerpt=stdout,
                stderr_excerpt=stderr,
                evidence_path=ev_path,
            )

        raw_ts = str(self.recorded_at_utc or "").strip()
        if raw_ts:
            if _parse_iso_utc(raw_ts) is None:
                raise ValueError(
                    f"CommandReceipt.recorded_at_utc must be valid ISO-8601 UTC, got {raw_ts!r}."
                )
            eff_ts = raw_ts
        else:
            eff_ts = utc_now_iso()

        object.__setattr__(self, "command", cmd)
        object.__setattr__(self, "stdout_excerpt", stdout)
        object.__setattr__(self, "stderr_excerpt", stderr)
        object.__setattr__(self, "evidence_path", ev_path)
        object.__setattr__(self, "sha256", eff_sha)
        object.__setattr__(self, "recorded_at_utc", eff_ts)

    def scrubbed(self) -> CommandReceipt:
        """Return a Bucket-A privacy-scrubbed copy with recomputed SHA-256."""
        cmd = scrub_private_text(self.command)
        stdout = scrub_private_text(self.stdout_excerpt)
        stderr = scrub_private_text(self.stderr_excerpt)
        ev_path = scrub_private_text(self.evidence_path)
        return CommandReceipt(
            command=cmd,
            exit_code=self.exit_code,
            stdout_excerpt=stdout,
            stderr_excerpt=stderr,
            evidence_path=ev_path,
            sha256="",
            recorded_at_utc=self.recorded_at_utc,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "command": self.command,
            "exit_code": self.exit_code,
            "stdout_excerpt": self.stdout_excerpt,
            "stderr_excerpt": self.stderr_excerpt,
            "evidence_path": self.evidence_path,
            "sha256": self.sha256,
            "recorded_at_utc": self.recorded_at_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CommandReceipt:
        return cls(
            command=data["command"],
            exit_code=data["exit_code"],
            stdout_excerpt=str(data.get("stdout_excerpt", "")),
            stderr_excerpt=str(data.get("stderr_excerpt", "")),
            evidence_path=str(data.get("evidence_path", "")),
            sha256=str(data.get("sha256", "")),
            recorded_at_utc=str(data.get("recorded_at_utc", "")),
        )


@dataclass(frozen=True)
class FrictionReceipt:
    """Observed wave friction event backed by a verifiable CommandReceipt."""

    wave_id: str
    wave_index: int
    fingerprint: str
    symptom: str
    source_path: str
    command_receipt: CommandReceipt
    affected_globs: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    latency_ms: float | None = None
    tokens_used: int | None = None
    resolved: bool = False
    recorded_at_utc: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.wave_id, str) or not self.wave_id.strip():
            raise ValueError("FrictionReceipt.wave_id must be a non-empty string.")
        if isinstance(self.wave_index, bool) or not isinstance(self.wave_index, int):
            raise TypeError("FrictionReceipt.wave_index must be an int (not bool).")
        if self.wave_index < 0:
            raise ValueError("FrictionReceipt.wave_index must be >= 0.")
        if not isinstance(self.fingerprint, str) or not self.fingerprint.strip():
            raise ValueError("FrictionReceipt.fingerprint must be a non-empty string.")
        if not isinstance(self.symptom, str) or not self.symptom.strip():
            raise ValueError("FrictionReceipt.symptom must be a non-empty string.")
        if not isinstance(self.command_receipt, CommandReceipt):
            raise TypeError(
                "FrictionReceipt.command_receipt must be a CommandReceipt instance."
            )
        if self.latency_ms is not None:
            if isinstance(self.latency_ms, bool) or not isinstance(
                self.latency_ms, (int, float)
            ):
                raise TypeError("FrictionReceipt.latency_ms must be a float or None.")
            lat_f = float(self.latency_ms)
            if not math.isfinite(lat_f) or lat_f < 0.0:
                raise ValueError("FrictionReceipt.latency_ms must be a finite float >= 0.")
            object.__setattr__(self, "latency_ms", lat_f)
        if self.tokens_used is not None and (
            isinstance(self.tokens_used, bool) or not isinstance(self.tokens_used, int)
        ):
            raise TypeError("FrictionReceipt.tokens_used must be an int or None.")

        raw_ts = str(self.recorded_at_utc or "").strip()
        if raw_ts:
            if _parse_iso_utc(raw_ts) is None:
                raise ValueError(
                    f"FrictionReceipt.recorded_at_utc must be valid ISO-8601 UTC, got {raw_ts!r}."
                )
            eff_ts = raw_ts
        else:
            eff_ts = utc_now_iso()

        object.__setattr__(self, "wave_id", self.wave_id.strip())
        object.__setattr__(self, "fingerprint", self.fingerprint.strip())
        object.__setattr__(self, "symptom", self.symptom.strip())
        object.__setattr__(self, "source_path", str(self.source_path or "").strip())
        object.__setattr__(
            self,
            "affected_globs",
            tuple(str(g).strip() for g in self.affected_globs if str(g).strip()),
        )
        object.__setattr__(
            self,
            "tags",
            tuple(str(t).strip() for t in self.tags if str(t).strip()),
        )
        object.__setattr__(self, "resolved", bool(self.resolved))
        object.__setattr__(self, "recorded_at_utc", eff_ts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "wave_id": self.wave_id,
            "wave_index": self.wave_index,
            "fingerprint": self.fingerprint,
            "symptom": self.symptom,
            "source_path": self.source_path,
            "command_receipt": self.command_receipt.to_dict(),
            "affected_globs": list(self.affected_globs),
            "tags": list(self.tags),
            "latency_ms": self.latency_ms,
            "tokens_used": self.tokens_used,
            "resolved": self.resolved,
            "recorded_at_utc": self.recorded_at_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FrictionReceipt:
        raw_cr = data["command_receipt"]
        cr = (
            raw_cr
            if isinstance(raw_cr, CommandReceipt)
            else CommandReceipt.from_dict(raw_cr)
        )
        return cls(
            wave_id=str(data["wave_id"]),
            wave_index=data["wave_index"],
            fingerprint=str(data["fingerprint"]),
            symptom=str(data["symptom"]),
            source_path=str(data.get("source_path", "")),
            command_receipt=cr,
            affected_globs=tuple(str(g) for g in (data.get("affected_globs") or ())),
            tags=tuple(str(t) for t in (data.get("tags") or ())),
            latency_ms=data.get("latency_ms"),
            tokens_used=data.get("tokens_used"),
            resolved=bool(data.get("resolved", False)),
            recorded_at_utc=str(data.get("recorded_at_utc", "")),
        )


@dataclass(frozen=True)
class EpistemicScarEmission:
    """Receipt-backed epistemic scar emitted from recurring friction clusters."""

    scar_id: str
    fingerprint: str
    symptom_pattern: str
    reason: str
    expiry_utc: str
    expiry_condition: str
    command_receipt: CommandReceipt
    source: str = "tool_failure"
    severity: str = "P1"
    affected_globs: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    wave_id: str = ""
    occurrence_count: int = 1
    deduplicated: bool = False
    persisted: bool = False
    provenance: str = "unit_verified"

    def __post_init__(self) -> None:
        if not isinstance(self.scar_id, str) or not self.scar_id.strip():
            raise ValueError("EpistemicScarEmission.scar_id must be a non-empty string.")
        if not isinstance(self.fingerprint, str) or not self.fingerprint.strip():
            raise ValueError(
                "EpistemicScarEmission.fingerprint must be a non-empty string."
            )
        if not isinstance(self.symptom_pattern, str) or not self.symptom_pattern.strip():
            raise ValueError(
                "EpistemicScarEmission.symptom_pattern must be a non-empty string."
            )
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("EpistemicScarEmission.reason must be a non-empty string.")
        if not isinstance(self.expiry_utc, str) or _parse_iso_utc(self.expiry_utc) is None:
            raise ValueError(
                f"EpistemicScarEmission.expiry_utc must be a valid ISO-8601 UTC timestamp, got {self.expiry_utc!r}."
            )
        if not isinstance(self.command_receipt, CommandReceipt):
            raise TypeError(
                "EpistemicScarEmission.command_receipt must be a CommandReceipt instance."
            )
        norm_source = str(self.source or "").strip().lower()
        if norm_source not in VALID_GRAVEYARD_SOURCES:
            raise ValueError(
                f"Invalid source {self.source!r}; expected one of {sorted(VALID_GRAVEYARD_SOURCES)}."
            )
        norm_severity = str(self.severity or "").strip().upper()
        if norm_severity not in VALID_SEVERITIES:
            raise ValueError(
                f"Invalid severity {self.severity!r}; expected one of {sorted(VALID_SEVERITIES)}."
            )
        if isinstance(self.occurrence_count, bool) or not isinstance(
            self.occurrence_count, int
        ) or self.occurrence_count < 1:
            raise ValueError("EpistemicScarEmission.occurrence_count must be an int >= 1.")
        norm_prov = str(self.provenance or "").strip()
        if norm_prov not in VALID_PROVENANCES:
            raise ValueError(
                f"Invalid provenance {self.provenance!r}; expected one of {sorted(VALID_PROVENANCES)}."
            )

        object.__setattr__(self, "scar_id", self.scar_id.strip())
        object.__setattr__(self, "fingerprint", self.fingerprint.strip())
        object.__setattr__(self, "symptom_pattern", self.symptom_pattern.strip())
        object.__setattr__(self, "reason", self.reason.strip())
        object.__setattr__(self, "expiry_utc", self.expiry_utc.strip())
        object.__setattr__(self, "expiry_condition", str(self.expiry_condition or "").strip())
        object.__setattr__(self, "source", norm_source)
        object.__setattr__(self, "severity", norm_severity)
        object.__setattr__(
            self,
            "affected_globs",
            tuple(str(g).strip() for g in self.affected_globs if str(g).strip()),
        )
        object.__setattr__(
            self,
            "tags",
            tuple(str(t).strip() for t in self.tags if str(t).strip()),
        )
        object.__setattr__(self, "wave_id", str(self.wave_id or "").strip())
        object.__setattr__(self, "deduplicated", bool(self.deduplicated))
        object.__setattr__(self, "persisted", bool(self.persisted))
        object.__setattr__(self, "provenance", norm_prov)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scar_id": self.scar_id,
            "fingerprint": self.fingerprint,
            "symptom_pattern": self.symptom_pattern,
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "expiry_condition": self.expiry_condition,
            "command_receipt": self.command_receipt.to_dict(),
            "source": self.source,
            "severity": self.severity,
            "affected_globs": list(self.affected_globs),
            "tags": list(self.tags),
            "wave_id": self.wave_id,
            "occurrence_count": self.occurrence_count,
            "deduplicated": self.deduplicated,
            "persisted": self.persisted,
            "provenance": self.provenance,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EpistemicScarEmission:
        raw_cr = data["command_receipt"]
        cr = (
            raw_cr
            if isinstance(raw_cr, CommandReceipt)
            else CommandReceipt.from_dict(raw_cr)
        )
        return cls(
            scar_id=str(data["scar_id"]),
            fingerprint=str(data["fingerprint"]),
            symptom_pattern=str(data["symptom_pattern"]),
            reason=str(data["reason"]),
            expiry_utc=str(data["expiry_utc"]),
            expiry_condition=str(data.get("expiry_condition", "")),
            command_receipt=cr,
            source=str(data.get("source", "tool_failure")),
            severity=str(data.get("severity", "P1")),
            affected_globs=tuple(str(g) for g in (data.get("affected_globs") or ())),
            tags=tuple(str(t) for t in (data.get("tags") or ())),
            wave_id=str(data.get("wave_id", "")),
            occurrence_count=int(data.get("occurrence_count", 1)),
            deduplicated=bool(data.get("deduplicated", False)),
            persisted=bool(data.get("persisted", False)),
            provenance=str(data.get("provenance", "unit_verified")),
        )


@dataclass(frozen=True)
class WaveCompoundingMetrics:
    """Real multi-wave compounding metrics with zero synthetic fallbacks."""

    waves_observed: int
    wave_ids: tuple[str, ...]
    total_friction_events: int
    unique_friction_fingerprints: int
    recurring_friction_events: int
    first_wave_friction_count: int
    latest_wave_friction_count: int
    recurring_friction_delta: int | None
    friction_reduction_pct: float | None
    repeat_failure_suppression_rate: float | None
    scars_emitted_count: int
    scars_deduplicated_count: int
    scar_dedup_ratio: float | None
    reopened_hypotheses_count: int
    dormant_hypotheses_count: int
    resurrected_work_rate: float | None
    latency_delta_ms: float | None
    token_delta: int | None
    compounding_trend: str
    provenance: str

    def __post_init__(self) -> None:
        if self.compounding_trend not in VALID_TRENDS:
            raise ValueError(
                f"Invalid compounding_trend {self.compounding_trend!r}; expected one of {sorted(VALID_TRENDS)}."
            )
        if self.provenance not in VALID_PROVENANCES:
            raise ValueError(
                f"Invalid provenance {self.provenance!r}; expected one of {sorted(VALID_PROVENANCES)}."
            )
        object.__setattr__(self, "wave_ids", tuple(str(w) for w in self.wave_ids))

    def to_dict(self) -> dict[str, Any]:
        return {
            "waves_observed": self.waves_observed,
            "wave_ids": list(self.wave_ids),
            "total_friction_events": self.total_friction_events,
            "unique_friction_fingerprints": self.unique_friction_fingerprints,
            "recurring_friction_events": self.recurring_friction_events,
            "first_wave_friction_count": self.first_wave_friction_count,
            "latest_wave_friction_count": self.latest_wave_friction_count,
            "recurring_friction_delta": self.recurring_friction_delta,
            "friction_reduction_pct": self.friction_reduction_pct,
            "repeat_failure_suppression_rate": self.repeat_failure_suppression_rate,
            "scars_emitted_count": self.scars_emitted_count,
            "scars_deduplicated_count": self.scars_deduplicated_count,
            "scar_dedup_ratio": self.scar_dedup_ratio,
            "reopened_hypotheses_count": self.reopened_hypotheses_count,
            "dormant_hypotheses_count": self.dormant_hypotheses_count,
            "resurrected_work_rate": self.resurrected_work_rate,
            "latency_delta_ms": self.latency_delta_ms,
            "token_delta": self.token_delta,
            "compounding_trend": self.compounding_trend,
            "provenance": self.provenance,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WaveCompoundingMetrics:
        return cls(
            waves_observed=int(data["waves_observed"]),
            wave_ids=tuple(str(w) for w in (data.get("wave_ids") or ())),
            total_friction_events=int(data["total_friction_events"]),
            unique_friction_fingerprints=int(data["unique_friction_fingerprints"]),
            recurring_friction_events=int(data["recurring_friction_events"]),
            first_wave_friction_count=int(data["first_wave_friction_count"]),
            latest_wave_friction_count=int(data["latest_wave_friction_count"]),
            recurring_friction_delta=data.get("recurring_friction_delta"),
            friction_reduction_pct=data.get("friction_reduction_pct"),
            repeat_failure_suppression_rate=data.get("repeat_failure_suppression_rate"),
            scars_emitted_count=int(data["scars_emitted_count"]),
            scars_deduplicated_count=int(data["scars_deduplicated_count"]),
            scar_dedup_ratio=data.get("scar_dedup_ratio"),
            reopened_hypotheses_count=int(data["reopened_hypotheses_count"]),
            dormant_hypotheses_count=int(data["dormant_hypotheses_count"]),
            resurrected_work_rate=data.get("resurrected_work_rate"),
            latency_delta_ms=data.get("latency_delta_ms"),
            token_delta=data.get("token_delta"),
            compounding_trend=str(data["compounding_trend"]),
            provenance=str(data["provenance"]),
        )


@dataclass(frozen=True)
class AutonomicFeedbackReport:
    """Complete audit report of an autonomic feedback pass."""

    repo_root: str
    read_only: bool
    evaluated_at_utc: str
    provenance: str
    radar_findings_count: int
    reopened_ids: tuple[str, ...]
    dormant_count: int
    friction_receipts_read: int
    recurring_clusters_found: int
    emitted_scars: tuple[EpistemicScarEmission, ...]
    new_scars_count: int
    deduplicated_scars_count: int
    compounding_metrics: WaveCompoundingMetrics
    source_paths: tuple[str, ...]
    mutated_files: tuple[str, ...]
    wisdom_cards: tuple[GraveyardWisdomCard, ...] = ()
    cone_wisdom_block: str = ""

    def __post_init__(self) -> None:
        if self.provenance not in VALID_PROVENANCES:
            raise ValueError(
                f"Invalid provenance {self.provenance!r}; expected one of {sorted(VALID_PROVENANCES)}."
            )
        if self.read_only and self.mutated_files:
            raise ValueError(
                "AutonomicFeedbackReport.mutated_files must be empty when read_only=True."
            )
        object.__setattr__(self, "reopened_ids", tuple(str(x) for x in self.reopened_ids))
        object.__setattr__(self, "emitted_scars", tuple(self.emitted_scars))
        object.__setattr__(self, "source_paths", tuple(str(x) for x in self.source_paths))
        object.__setattr__(self, "mutated_files", tuple(str(x) for x in self.mutated_files))
        object.__setattr__(self, "wisdom_cards", tuple(self.wisdom_cards))
        object.__setattr__(self, "cone_wisdom_block", str(self.cone_wisdom_block or ""))

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "read_only": self.read_only,
            "evaluated_at_utc": self.evaluated_at_utc,
            "provenance": self.provenance,
            "radar_findings_count": self.radar_findings_count,
            "reopened_ids": list(self.reopened_ids),
            "dormant_count": self.dormant_count,
            "friction_receipts_read": self.friction_receipts_read,
            "recurring_clusters_found": self.recurring_clusters_found,
            "emitted_scars": [s.to_dict() for s in self.emitted_scars],
            "new_scars_count": self.new_scars_count,
            "deduplicated_scars_count": self.deduplicated_scars_count,
            "compounding_metrics": self.compounding_metrics.to_dict(),
            "source_paths": list(self.source_paths),
            "mutated_files": list(self.mutated_files),
            "wisdom_cards": [c.to_dict() for c in self.wisdom_cards],
            "cone_wisdom_block": self.cone_wisdom_block,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AutonomicFeedbackReport:
        raw_scars = data.get("emitted_scars") or ()
        scars = tuple(
            s if isinstance(s, EpistemicScarEmission) else EpistemicScarEmission.from_dict(s)
            for s in raw_scars
        )
        raw_metrics = data["compounding_metrics"]
        metrics = (
            raw_metrics
            if isinstance(raw_metrics, WaveCompoundingMetrics)
            else WaveCompoundingMetrics.from_dict(raw_metrics)
        )
        raw_cards = data.get("wisdom_cards") or ()
        wisdom_cards = tuple(
            c if isinstance(c, GraveyardWisdomCard) else GraveyardWisdomCard.from_dict(c)
            for c in raw_cards
        )
        return cls(
            repo_root=str(data["repo_root"]),
            read_only=bool(data["read_only"]),
            evaluated_at_utc=str(data["evaluated_at_utc"]),
            provenance=str(data["provenance"]),
            radar_findings_count=int(data["radar_findings_count"]),
            reopened_ids=tuple(str(x) for x in (data.get("reopened_ids") or ())),
            dormant_count=int(data["dormant_count"]),
            friction_receipts_read=int(data["friction_receipts_read"]),
            recurring_clusters_found=int(data["recurring_clusters_found"]),
            emitted_scars=scars,
            new_scars_count=int(data["new_scars_count"]),
            deduplicated_scars_count=int(data["deduplicated_scars_count"]),
            compounding_metrics=metrics,
            source_paths=tuple(str(x) for x in (data.get("source_paths") or ())),
            mutated_files=tuple(str(x) for x in (data.get("mutated_files") or ())),
            wisdom_cards=wisdom_cards,
            cone_wisdom_block=str(data.get("cone_wisdom_block", "")),
        )


def _load_graveyard_records(graveyard_path: Path) -> list[dict[str, Any]]:
    """Read raw JSONL records from `.ops/graveyard.jsonl` (read-only)."""
    records: list[dict[str, Any]] = []
    if not graveyard_path.is_file():
        return records
    try:
        text = graveyard_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return records
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _load_existing_graveyard_keys(graveyard_path: Path) -> tuple[set[str], set[str]]:
    """Read existing scar_ids and fingerprints from `.ops/graveyard.jsonl` (read-only)."""
    scar_ids: set[str] = set()
    fingerprints: set[str] = set()
    if not graveyard_path.is_file():
        return scar_ids, fingerprints
    try:
        text = graveyard_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return scar_ids, fingerprints
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        sid = str(obj.get("scar_id") or obj.get("id") or "").strip()
        fp = str(obj.get("fingerprint") or "").strip()
        if sid:
            scar_ids.add(sid)
        if fp:
            fingerprints.add(fp)
    return scar_ids, fingerprints


def _parse_friction_record(
    raw: Mapping[str, Any],
    *,
    source_path: str,
    default_wave_index: int = 0,
) -> FrictionReceipt | None:
    """Parse a raw JSON object into a FrictionReceipt, failing closed if invalid."""
    if not isinstance(raw, Mapping):
        return None
    if "command_receipt" in raw and isinstance(raw.get("command_receipt"), (Mapping, CommandReceipt)):
        try:
            data = dict(raw)
            data.setdefault("source_path", source_path)
            data.setdefault("wave_index", default_wave_index)
            if not data.get("fingerprint") and data.get("symptom"):
                data["fingerprint"] = compute_scar_fingerprint(
                    str(data.get("source", "tool_failure")),
                    str(data["symptom"]),
                    data.get("affected_globs") or (),
                )
            return FrictionReceipt.from_dict(data)
        except (KeyError, TypeError, ValueError):
            return None

    # Support structured RSI / epistemic memory JSON records that carry symptom + command/exit_code.
    symptom = str(
        raw.get("symptom")
        or raw.get("symptom_pattern")
        or raw.get("error")
        or raw.get("summary")
        or ""
    ).strip()
    command = str(raw.get("command") or raw.get("cmd") or "").strip()
    raw_exit = raw.get("exit_code")
    if not symptom or not command or isinstance(raw_exit, bool) or not isinstance(raw_exit, int):
        return None

    wave_id = str(raw.get("wave_id") or raw.get("wave") or "wave-0").strip()
    raw_idx = raw.get("wave_index", default_wave_index)
    wave_index = raw_idx if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) and raw_idx >= 0 else default_wave_index
    globs = tuple(str(g).strip() for g in (raw.get("affected_globs") or raw.get("owned_globs") or ()) if str(g).strip())
    tags = tuple(str(t).strip() for t in (raw.get("tags") or ()) if str(t).strip())
    fp = str(raw.get("fingerprint") or "").strip() or compute_scar_fingerprint(
        "tool_failure", symptom, globs
    )
    try:
        cr = CommandReceipt(
            command=command,
            exit_code=raw_exit,
            stdout_excerpt=str(raw.get("stdout_excerpt") or raw.get("stdout") or ""),
            stderr_excerpt=str(raw.get("stderr_excerpt") or raw.get("stderr") or ""),
            evidence_path=str(raw.get("evidence_path") or source_path),
            recorded_at_utc=str(raw.get("recorded_at_utc") or raw.get("timestamp") or ""),
        )
        return FrictionReceipt(
            wave_id=wave_id,
            wave_index=wave_index,
            fingerprint=fp,
            symptom=symptom,
            source_path=source_path,
            command_receipt=cr,
            affected_globs=globs,
            tags=tags,
            latency_ms=raw.get("latency_ms"),
            tokens_used=raw.get("tokens_used"),
            resolved=bool(raw.get("resolved", False)),
            recorded_at_utc=str(raw.get("recorded_at_utc") or raw.get("timestamp") or ""),
        )
    except (TypeError, ValueError):
        return None


def _read_friction_file(path: Path, repo_root: Path) -> list[FrictionReceipt]:
    """Read FrictionReceipts from a JSON or JSONL file."""
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    try:
        rel_source = str(path.resolve().relative_to(repo_root.resolve())).replace("\\", "/")
    except ValueError:
        rel_source = str(path)

    receipts: list[FrictionReceipt] = []
    if path.suffix.lower() == ".jsonl":
        for idx, line in enumerate(text.splitlines()):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, Mapping):
                parsed = _parse_friction_record(obj, source_path=rel_source, default_wave_index=idx)
                if parsed is not None:
                    receipts.append(parsed)
    else:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError:
            return []
        if isinstance(raw, list):
            for idx, item in enumerate(raw):
                if isinstance(item, Mapping):
                    parsed = _parse_friction_record(item, source_path=rel_source, default_wave_index=idx)
                    if parsed is not None:
                        receipts.append(parsed)
        elif isinstance(raw, Mapping):
            items = raw.get("friction_receipts") or raw.get("receipts") or raw.get("events")
            if isinstance(items, list):
                for idx, item in enumerate(items):
                    if isinstance(item, Mapping):
                        parsed = _parse_friction_record(item, source_path=rel_source, default_wave_index=idx)
                        if parsed is not None:
                            receipts.append(parsed)
            else:
                parsed = _parse_friction_record(raw, source_path=rel_source, default_wave_index=0)
                if parsed is not None:
                    receipts.append(parsed)
    return receipts


def _collect_git_revert_fix_signals(repo_root: Path, *, timeout_s: float = 5.0) -> list[FrictionReceipt]:
    """Read-only `git log` inspection for revert/fix recurrence signals (graceful fallback)."""
    cmd = ["git", "log", "-n", "25", "--pretty=format:%H%x1f%aI%x1f%s"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []

    receipts: list[FrictionReceipt] = []
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    # Oldest first so wave_index increases monotonically.
    for idx, line in enumerate(reversed(lines)):
        parts = line.split("\x1f", 2)
        if len(parts) != 3:
            continue
        commit_hash, author_iso, subject = parts
        subject_clean = subject.strip()
        if not subject_clean or not _GIT_REVERT_FIX_RE.search(subject_clean):
            continue
        norm_ts = author_iso.strip()
        if _parse_iso_utc(norm_ts) is None:
            norm_ts = utc_now_iso()
        fp = compute_scar_fingerprint("tool_failure", subject_clean)
        cr = CommandReceipt(
            command="git log -n 25 --pretty=format:%H%x1f%aI%x1f%s",
            exit_code=0,
            stdout_excerpt=f"{commit_hash[:12]} {subject_clean}",
            evidence_path=".git",
            recorded_at_utc=norm_ts,
        )
        receipts.append(
            FrictionReceipt(
                wave_id=f"git-{commit_hash[:8]}",
                wave_index=idx,
                fingerprint=fp,
                symptom=subject_clean,
                source_path=".git",
                command_receipt=cr,
                tags=("git_history", "revert_or_fix"),
                recorded_at_utc=norm_ts,
            )
        )
    return receipts


def _compute_compounding_metrics(
    receipts: Sequence[FrictionReceipt],
    *,
    emitted_scars: Sequence[EpistemicScarEmission],
    reopened_count: int,
    dormant_count: int,
    min_recurrence: int,
    provenance: str,
) -> WaveCompoundingMetrics:
    """Compute real multi-wave compounding metrics with zero synthetic fallbacks."""
    by_wave: dict[tuple[int, str], list[FrictionReceipt]] = defaultdict(list)
    fp_counts: dict[str, int] = defaultdict(int)
    for r in receipts:
        by_wave[(r.wave_index, r.wave_id)].append(r)
        fp_counts[r.fingerprint] += 1

    ordered_waves = sorted(by_wave.keys(), key=lambda k: (k[0], k[1]))
    waves_observed = len(ordered_waves)
    wave_ids = tuple(w_id for _, w_id in ordered_waves)

    total_friction = len(receipts)
    unique_fps = len(fp_counts)
    recurring_events = sum(c for c in fp_counts.values() if c >= min_recurrence)

    if waves_observed >= 1:
        first_wave_receipts = by_wave[ordered_waves[0]]
        latest_wave_receipts = by_wave[ordered_waves[-1]]
        first_count = len(first_wave_receipts)
        latest_count = len(latest_wave_receipts)
    else:
        first_wave_receipts = []
        latest_wave_receipts = []
        first_count = 0
        latest_count = 0

    if waves_observed >= 2:
        recurring_delta: int | None = latest_count - first_count
        if first_count > 0:
            reduction_pct: float | None = ((first_count - latest_count) / first_count) * 100.0
        else:
            reduction_pct = None
        first_fps = {r.fingerprint for r in first_wave_receipts}
        latest_fps = {r.fingerprint for r in latest_wave_receipts}
        if first_fps:
            suppression_rate: float | None = len(first_fps - latest_fps) / len(first_fps)
        else:
            suppression_rate = None
    else:
        recurring_delta = None
        reduction_pct = None
        suppression_rate = None

    scars_emitted_count = len(emitted_scars)
    scars_deduplicated_count = sum(1 for s in emitted_scars if s.deduplicated)
    scar_dedup_ratio: float | None = (
        scars_deduplicated_count / scars_emitted_count if scars_emitted_count > 0 else None
    )

    total_hyp = dormant_count + reopened_count
    resurrected_work_rate: float | None = (
        reopened_count / total_hyp if total_hyp > 0 else None
    )

    # Real observed latency and token deltas across waves that actually carry measurements.
    wave_latencies: list[float] = []
    wave_tokens: list[int] = []
    for key in ordered_waves:
        w_recs = by_wave[key]
        lats = [r.latency_ms for r in w_recs if r.latency_ms is not None]
        if lats:
            wave_latencies.append(sum(lats) / len(lats))
        toks = [r.tokens_used for r in w_recs if r.tokens_used is not None]
        if toks:
            wave_tokens.append(sum(toks))

    latency_delta_ms: float | None = (
        wave_latencies[-1] - wave_latencies[0] if len(wave_latencies) >= 2 else None
    )
    token_delta: int | None = (
        wave_tokens[-1] - wave_tokens[0] if len(wave_tokens) >= 2 else None
    )

    if recurring_delta is None:
        trend = "insufficient_data"
    elif recurring_delta < 0:
        trend = "improving"
    elif recurring_delta > 0:
        trend = "regressing"
    else:
        trend = "flat"

    return WaveCompoundingMetrics(
        waves_observed=waves_observed,
        wave_ids=wave_ids,
        total_friction_events=total_friction,
        unique_friction_fingerprints=unique_fps,
        recurring_friction_events=recurring_events,
        first_wave_friction_count=first_count,
        latest_wave_friction_count=latest_count,
        recurring_friction_delta=recurring_delta,
        friction_reduction_pct=reduction_pct,
        repeat_failure_suppression_rate=suppression_rate,
        scars_emitted_count=scars_emitted_count,
        scars_deduplicated_count=scars_deduplicated_count,
        scar_dedup_ratio=scar_dedup_ratio,
        reopened_hypotheses_count=reopened_count,
        dormant_hypotheses_count=dormant_count,
        resurrected_work_rate=resurrected_work_rate,
        latency_delta_ms=latency_delta_ms,
        token_delta=token_delta,
        compounding_trend=trend,
        provenance=provenance,
    )


class AutonomicFeedbackLoop:
    """Autonomic feedback engine bridging Reopen Radar and Graveyard Scars."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        store_path: str | Path | None = None,
        graveyard_path: str | Path | None = None,
        cards_path: str | Path | None = None,
        default_ttl_days: int = 30,
    ) -> None:
        if isinstance(default_ttl_days, bool) or not isinstance(default_ttl_days, int) or default_ttl_days < 1:
            raise ValueError("default_ttl_days must be a positive integer.")
        self.repo_root = Path(repo_root).resolve()
        self.store_path = store_path if store_path is not None else DEFAULT_STORE_REL
        self.graveyard_path = resolve_graveyard_path(
            self.repo_root, graveyard_path=graveyard_path
        )
        if cards_path is None:
            self.cards_path = self.repo_root / DEFAULT_WISDOM_CARDS_REL
        else:
            cp = Path(cards_path)
            self.cards_path = cp if cp.is_absolute() else (self.repo_root / cp).resolve()
        self.default_ttl_days = default_ttl_days

    def _discover_live_friction_files(self) -> list[Path]:
        ops_dir = self.repo_root / ".ops"
        discovered: list[Path] = []
        rsi_dir = ops_dir / "rsi"
        if rsi_dir.is_dir():
            discovered.extend(sorted(rsi_dir.glob("*.json")))
            discovered.extend(sorted(rsi_dir.glob("*.jsonl")))
        epistemic_dir = ops_dir / "epistemic_memory"
        if epistemic_dir.is_dir():
            discovered.extend(sorted(epistemic_dir.glob("*.jsonl")))
        return discovered

    def run(
        self,
        *,
        read_only: bool = True,
        friction_receipts: Sequence[FrictionReceipt | Mapping[str, Any]] | None = None,
        friction_log_paths: Sequence[str | Path] | None = None,
        wave_telemetry: Mapping[str, Any] | None = None,
        overrides: Mapping[str, Any] | None = None,
        min_recurrence: int = 2,
        now_utc: str | None = None,
    ) -> AutonomicFeedbackReport:
        if isinstance(min_recurrence, bool) or not isinstance(min_recurrence, int) or min_recurrence < 1:
            raise ValueError("min_recurrence must be a positive integer.")

        evaluated_at = now_utc or utc_now_iso()
        now_dt = _parse_iso_utc(evaluated_at)
        if now_dt is None:
            raise ValueError(f"Invalid now_utc ISO-8601 timestamp: {evaluated_at!r}")

        is_live = (
            friction_receipts is None
            and overrides is None
            and wave_telemetry is None
        )
        provenance = "live_verified" if is_live else "unit_verified"

        source_paths_set: set[str] = set()
        mutated_files_list: list[str] = []

        # 1. Reopen Radar registry & wave telemetry evaluation
        registry = ReopenRadarRegistry(
            store_path=self.store_path,
            repo_root=self.repo_root,
        )
        if registry.store_path.is_file():
            try:
                source_paths_set.add(
                    str(registry.store_path.relative_to(self.repo_root)).replace("\\", "/")
                )
            except ValueError:
                source_paths_set.add(str(registry.store_path))

        wave_eval = evaluate_wave_telemetry(
            self.repo_root,
            store_path=self.store_path,
            wave_telemetry=wave_telemetry,
            overrides=overrides,
            dry_run=read_only,
            now_utc=evaluated_at,
        )
        source_paths_set.update(wave_eval.telemetry_sources)

        if (
            not read_only
            and (wave_eval.reopened_count > 0 or wave_eval.dormant_checked > 0)
            and registry.store_path.is_file()
        ):
            mutated_files_list.append(str(registry.store_path))

        # Refresh counts from post-eval state
        post_registry = ReopenRadarRegistry(
            store_path=self.store_path,
            repo_root=self.repo_root,
        )
        dormant_count = len(post_registry.list_dormant())
        reopened_ids = wave_eval.reopened_ids
        radar_findings_count = len(post_registry.list_all())

        # 2. Load existing graveyard scars and pre-existing records for deduplication & wisdom synthesis
        pre_graveyard_records = _load_graveyard_records(self.graveyard_path)
        existing_scar_ids, existing_fingerprints = _load_existing_graveyard_keys(
            self.graveyard_path
        )
        if self.graveyard_path.is_file():
            try:
                source_paths_set.add(
                    str(self.graveyard_path.relative_to(self.repo_root)).replace("\\", "/")
                )
            except ValueError:
                source_paths_set.add(str(self.graveyard_path))

        # 3. Ingest friction receipts
        all_receipts: list[FrictionReceipt] = []
        if friction_receipts is not None:
            for idx, item in enumerate(friction_receipts):
                if isinstance(item, FrictionReceipt):
                    all_receipts.append(item)
                elif isinstance(item, Mapping):
                    parsed = _parse_friction_record(
                        item, source_path="caller_friction_receipts", default_wave_index=idx
                    )
                    if parsed is not None:
                        all_receipts.append(parsed)
                else:
                    raise TypeError(
                        f"Expected FrictionReceipt or Mapping, got {type(item).__name__}."
                    )
            source_paths_set.add("caller_friction_receipts")

        log_paths: list[Path] = []
        if friction_log_paths is not None:
            for lp in friction_log_paths:
                p = Path(lp)
                if not p.is_absolute():
                    p = (self.repo_root / p).resolve()
                log_paths.append(p)
        elif friction_receipts is None:
            log_paths.extend(self._discover_live_friction_files())

        for lp in log_paths:
            if lp.is_file():
                try:
                    source_paths_set.add(
                        str(lp.resolve().relative_to(self.repo_root)).replace("\\", "/")
                    )
                except ValueError:
                    source_paths_set.add(str(lp))
                all_receipts.extend(_read_friction_file(lp, self.repo_root))

        # 4. Safe read-only git log inspection when running on live repo without synthetic receipts
        if friction_receipts is None and friction_log_paths is None:
            git_receipts = _collect_git_revert_fix_signals(self.repo_root)
            if git_receipts:
                source_paths_set.add(".git")
                all_receipts.extend(git_receipts)

        # 5. Cluster recurring friction and emit deduplicated, scrubbed epistemic scars
        clusters: dict[str, list[FrictionReceipt]] = defaultdict(list)
        for rec in all_receipts:
            clusters[rec.fingerprint].append(rec)

        recurring_clusters = {
            fp: recs for fp, recs in clusters.items() if len(recs) >= min_recurrence
        }

        expiry_dt = now_dt + timedelta(days=self.default_ttl_days)
        expiry_utc = expiry_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        emitted_scars: list[EpistemicScarEmission] = []
        seen_in_run_ids: set[str] = set()
        seen_in_run_fps: set[str] = set()
        persisted_any_scar = False

        for fp in sorted(recurring_clusters.keys()):
            recs = sorted(
                recurring_clusters[fp], key=lambda r: (r.wave_index, r.recorded_at_utc)
            )
            latest = recs[-1]
            merged_globs = tuple(
                sorted({g for r in recs for g in r.affected_globs if g})
            )
            merged_tags = tuple(
                sorted({t for r in recs for t in r.tags if t} | {"autonomic_feedback"})
            )

            scrubbed_symptom = scrub_private_text(latest.symptom)
            scrubbed_cr = latest.command_receipt.scrubbed()
            scar_fp = (
                fp
                if fp.startswith("sha256:")
                else compute_scar_fingerprint("tool_failure", scrubbed_symptom, merged_globs)
            )
            scar_id = derive_scar_id(scar_fp)
            scrubbed_reason = scrub_private_text(
                f"Recurring friction observed {len(recs)} times across waves "
                f"({', '.join(sorted({r.wave_id for r in recs}))}) for symptom: {scrubbed_symptom}"
            )
            expiry_condition = (
                f"Expires after {self.default_ttl_days}d TTL or when recurring friction "
                f"fingerprint {scar_fp[:19]} is hardened by a regression test."
            )

            is_dup = (
                scar_id in existing_scar_ids
                or scar_fp in existing_fingerprints
                or fp in existing_fingerprints
                or scar_id in seen_in_run_ids
                or scar_fp in seen_in_run_fps
            )
            seen_in_run_ids.add(scar_id)
            seen_in_run_fps.add(scar_fp)

            persisted = False
            if not read_only and not is_dup:
                record_graveyard_scar(
                    self.repo_root,
                    summary=scrubbed_symptom,
                    symptom_pattern=scrubbed_symptom,
                    source="tool_failure",
                    severity="P1",
                    reason=scrubbed_reason,
                    expires_utc=expiry_utc,
                    expiry_condition=expiry_condition,
                    falsifying_receipt=json.dumps(
                        scrubbed_cr.to_dict(), sort_keys=True
                    ),
                    falsifying_receipt_sha256=scrubbed_cr.sha256,
                    fingerprint=scar_fp,
                    scar_id=scar_id,
                    owned_globs=merged_globs,
                    tags=merged_tags,
                    hit_count=len(recs),
                    graveyard_path=self.graveyard_path,
                )
                persisted = True
                persisted_any_scar = True
                existing_scar_ids.add(scar_id)
                existing_fingerprints.add(scar_fp)

            emitted_scars.append(
                EpistemicScarEmission(
                    scar_id=scar_id,
                    fingerprint=scar_fp,
                    symptom_pattern=scrubbed_symptom,
                    reason=scrubbed_reason,
                    expiry_utc=expiry_utc,
                    expiry_condition=expiry_condition,
                    command_receipt=scrubbed_cr,
                    source="tool_failure",
                    severity="P1",
                    affected_globs=merged_globs,
                    tags=merged_tags,
                    wave_id=latest.wave_id,
                    occurrence_count=len(recs),
                    deduplicated=is_dup,
                    persisted=persisted,
                    provenance=provenance,
                )
            )

        if persisted_any_scar and not read_only:
            mutated_files_list.append(str(self.graveyard_path))

        # 6. Synthesize & persist Graveyard Wisdom Cards and render cone wisdom block
        existing_cards = load_wisdom_cards(self.cards_path)
        wisdom_records: list[dict[str, Any]] = []
        emitted_scar_ids = {s.scar_id for s in emitted_scars}
        emitted_scar_fps = {s.fingerprint for s in emitted_scars}

        for scar in emitted_scars:
            prov_links: list[str] = []
            if scar.command_receipt.evidence_path:
                prov_links.append(scar.command_receipt.evidence_path)
            if scar.command_receipt.sha256:
                prov_links.append(f"receipt:sha256:{scar.command_receipt.sha256[:16]}")
            wisdom_records.append(
                {
                    "title": scar.symptom_pattern,
                    "summary": scar.symptom_pattern,
                    "source_kind": scar.source,
                    "source_ref": scar.scar_id,
                    "reason": scar.reason,
                    "expiry_utc": scar.expiry_utc,
                    "severity": scar.severity,
                    "provenance_links": tuple(prov_links),
                    "tags": scar.tags,
                }
            )

        for hid in reopened_ids:
            hyp = post_registry.get(hid)
            if hyp is not None:
                wisdom_records.append(
                    {
                        "title": hyp.title,
                        "summary": hyp.description or hyp.title,
                        "source_kind": "reopen_radar",
                        "source_ref": hyp.hypothesis_id,
                        "reason": hyp.reason_deferred or hyp.description or hyp.title,
                        "expiry_utc": expiry_utc,
                        "severity": "P1",
                        "provenance_links": (f"reopen_radar:{hyp.hypothesis_id}",),
                        "tags": tuple(hyp.tags) + ("reopened",),
                    }
                )

        for g_rec in pre_graveyard_records:
            g_status = str(g_rec.get("status") or "").strip().lower()
            if g_status in _INACTIVE_GRAVEYARD_STATUSES:
                continue
            g_sid = str(g_rec.get("scar_id") or g_rec.get("id") or "").strip()
            g_fp = str(g_rec.get("fingerprint") or "").strip()
            if (g_sid and g_sid in emitted_scar_ids) or (g_fp and g_fp in emitted_scar_fps):
                continue
            wisdom_records.append(g_rec)

        wisdom_cards = tuple(
            synthesize_wisdom_cards(
                wisdom_records,
                existing_cards=existing_cards,
                now_utc=evaluated_at,
                default_ttl_days=self.default_ttl_days,
            )
        )
        cone_wisdom_block = format_wisdom_cards_for_cone(
            wisdom_cards,
            now_utc=evaluated_at,
        )
        if not read_only and wisdom_cards:
            save_wisdom_cards(self.cards_path, wisdom_cards)
            mutated_files_list.append(str(self.cards_path))

        new_scars_count = sum(1 for s in emitted_scars if not s.deduplicated)
        deduplicated_scars_count = sum(1 for s in emitted_scars if s.deduplicated)

        compounding_metrics = _compute_compounding_metrics(
            all_receipts,
            emitted_scars=emitted_scars,
            reopened_count=len(reopened_ids),
            dormant_count=dormant_count,
            min_recurrence=min_recurrence,
            provenance=provenance,
        )

        return AutonomicFeedbackReport(
            repo_root=str(self.repo_root),
            read_only=read_only,
            evaluated_at_utc=evaluated_at,
            provenance=provenance,
            radar_findings_count=radar_findings_count,
            reopened_ids=reopened_ids,
            dormant_count=dormant_count,
            friction_receipts_read=len(all_receipts),
            recurring_clusters_found=len(recurring_clusters),
            emitted_scars=tuple(emitted_scars),
            new_scars_count=new_scars_count,
            deduplicated_scars_count=deduplicated_scars_count,
            compounding_metrics=compounding_metrics,
            source_paths=tuple(sorted(source_paths_set)),
            mutated_files=() if read_only else tuple(dict.fromkeys(mutated_files_list)),
            wisdom_cards=wisdom_cards,
            cone_wisdom_block=cone_wisdom_block,
        )


def render_autonomic_wisdom_cone(
    repo_root: Path | str,
    *,
    cards_path: str | Path | None = None,
    char_budget: int = 2400,
    now_utc: str | None = None,
) -> str:
    """Load persisted graveyard wisdom cards and render an anti-bloat cone block."""
    root = Path(repo_root).resolve()
    if cards_path is None:
        resolved_cards_path = root / DEFAULT_WISDOM_CARDS_REL
    else:
        cp = Path(cards_path)
        resolved_cards_path = cp if cp.is_absolute() else (root / cp).resolve()
    cards = load_wisdom_cards(resolved_cards_path)
    return format_wisdom_cards_for_cone(
        cards,
        char_budget=char_budget,
        now_utc=now_utc,
    )


def run_autonomic_feedback(
    repo_root: Path | str,
    *,
    read_only: bool = True,
    store_path: str | Path | None = None,
    graveyard_path: str | Path | None = None,
    cards_path: str | Path | None = None,
    friction_receipts: Sequence[FrictionReceipt | Mapping[str, Any]] | None = None,
    friction_log_paths: Sequence[str | Path] | None = None,
    wave_telemetry: Mapping[str, Any] | None = None,
    overrides: Mapping[str, Any] | None = None,
    min_recurrence: int = 2,
    default_ttl_days: int = 30,
    now_utc: str | None = None,
) -> AutonomicFeedbackReport:
    """Convenience entrypoint for running the Reopen Radar autonomic feedback loop."""
    loop = AutonomicFeedbackLoop(
        repo_root,
        store_path=store_path,
        graveyard_path=graveyard_path,
        cards_path=cards_path,
        default_ttl_days=default_ttl_days,
    )
    return loop.run(
        read_only=read_only,
        friction_receipts=friction_receipts,
        friction_log_paths=friction_log_paths,
        wave_telemetry=wave_telemetry,
        overrides=overrides,
        min_recurrence=min_recurrence,
        now_utc=now_utc,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the Reopen Radar autonomic feedback loop."""
    parser = argparse.ArgumentParser(
        prog="fractalpus.reopen_radar.autonomic_feedback",
        description="Run Reopen Radar autonomic feedback loop.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (default: current working directory).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--read-only",
        action="store_true",
        default=True,
        help="Evaluate without mutating any files (default).",
    )
    mode_group.add_argument(
        "--write",
        action="store_true",
        default=False,
        help="Persist non-duplicate scars and radar updates.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit full JSON report to stdout.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    read_only = not args.write

    report = run_autonomic_feedback(
        Path(args.repo_root),
        read_only=read_only,
    )
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"[autonomic_feedback] provenance={report.provenance} "
            f"read_only={report.read_only} "
            f"friction_receipts={report.friction_receipts_read} "
            f"recurring_clusters={report.recurring_clusters_found} "
            f"new_scars={report.new_scars_count} "
            f"dedup_scars={report.deduplicated_scars_count} "
            f"trend={report.compounding_metrics.compounding_trend}"
        )
    return 0


__all__ = [
    "VALID_PROVENANCES",
    "VALID_TRENDS",
    "AutonomicFeedbackLoop",
    "AutonomicFeedbackReport",
    "CommandReceipt",
    "EpistemicScarEmission",
    "FrictionReceipt",
    "WaveCompoundingMetrics",
    "main",
    "render_autonomic_wisdom_cone",
    "run_autonomic_feedback",
    "scrub_private_text",
]


if __name__ == "__main__":
    raise SystemExit(main())
