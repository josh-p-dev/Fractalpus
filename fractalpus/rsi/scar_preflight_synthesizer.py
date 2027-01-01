"""Synthesize recurring scars into deduplicated, expiring preflight checks.

Pure Python standard-library module with atomic JSON persistence via
``fractalpus.fs_atomic``. Does not import ``telemetry_miner``.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

SCHEMA_VERSION = "1.0"
DEFAULT_MIN_OCCURRENCES = 2
DEFAULT_EXPIRY_DAYS = 30
_SEVERITY_RANK = {"critical": 4, "high": 3, "error": 3, "medium": 2, "warn": 2, "warning": 2, "low": 1, "info": 0}
_WHITESPACE_RE = re.compile(r"\s+")


def _utc_now(now: datetime | str | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    parsed = _parse_iso_utc(now)
    if parsed is None:
        raise ValueError(f"Invalid UTC timestamp: {now!r}")
    return parsed


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalize_token(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return _WHITESPACE_RE.sub(" ", value.strip()).lower()


def _extract_field(item: Mapping[str, Any], *names: str) -> str:
    for name in names:
        val = item.get(name)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _scar_to_mapping(scar: Any) -> Mapping[str, Any] | None:
    if isinstance(scar, Mapping):
        return scar
    to_dict = getattr(scar, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        if isinstance(data, Mapping):
            return data
    return None


def _build_cluster_key(pattern: str, language: str, title: str) -> str:
    norm_lang = _normalize_token(language) or "generic"
    norm_pattern = _normalize_token(pattern)
    norm_title = _normalize_token(title)
    basis = norm_pattern or norm_title
    return f"{norm_lang}:{basis}"


def _build_check_id(cluster_key: str) -> str:
    digest = hashlib.sha256(cluster_key.encode("utf-8")).hexdigest()[:12]
    return f"preflight-{digest}"


def _pick_higher_severity(current: str, candidate: str) -> str:
    cur_norm = _normalize_token(current) or "medium"
    cand_norm = _normalize_token(candidate) or "medium"
    if _SEVERITY_RANK.get(cand_norm, 2) > _SEVERITY_RANK.get(cur_norm, 2):
        return cand_norm
    return cur_norm


@dataclass(frozen=True)
class PreflightCheckSpec:
    """Executable preflight check specification derived from recurring scars."""

    check_id: str
    cluster_key: str
    title: str
    pattern: str
    language: str
    severity: str
    occurrences: int
    sample_scar_ids: tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""
    expiry_utc: str = ""
    created_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "cluster_key": self.cluster_key,
            "title": self.title,
            "pattern": self.pattern,
            "language": self.language,
            "severity": self.severity,
            "occurrences": int(self.occurrences),
            "sample_scar_ids": list(self.sample_scar_ids),
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "created_at_utc": self.created_at_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PreflightCheckSpec:
        if not isinstance(data, Mapping):
            raise TypeError(f"PreflightCheckSpec data must be a Mapping, got {type(data).__name__}")
        valid_names = {f.name for f in fields(cls)}
        kwargs: dict[str, Any] = {k: v for k, v in data.items() if k in valid_names}
        for req in ("check_id", "cluster_key", "title", "pattern", "language", "severity"):
            val = kwargs.get(req)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"PreflightCheckSpec.{req} must be a non-empty string")
        occ = kwargs.get("occurrences", 0)
        if isinstance(occ, bool) or not isinstance(occ, int) or occ < 1:
            raise ValueError(f"PreflightCheckSpec.occurrences must be an int >= 1, got {occ!r}")
        kwargs["occurrences"] = occ
        sample_ids = kwargs.get("sample_scar_ids", ())
        if isinstance(sample_ids, (list, tuple)):
            kwargs["sample_scar_ids"] = tuple(str(x) for x in sample_ids if str(x).strip())
        else:
            raise TypeError("PreflightCheckSpec.sample_scar_ids must be a list or tuple")
        return cls(**kwargs)


@dataclass(frozen=True)
class ScarPreflightSynthesisReport:
    """Summary report produced by :func:`synthesize_preflight_checks`."""

    specs: tuple[PreflightCheckSpec, ...]
    total_scars_seen: int
    clusters_evaluated: int
    persisted_path: str | None
    generated_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "specs": [spec.to_dict() for spec in self.specs],
            "total_scars_seen": int(self.total_scars_seen),
            "clusters_evaluated": int(self.clusters_evaluated),
            "persisted_path": self.persisted_path,
            "generated_at_utc": self.generated_at_utc,
        }


def synthesize_preflight_checks(
    scars: Sequence[Any],
    *,
    min_occurrences: int = DEFAULT_MIN_OCCURRENCES,
    expiry_days: int = DEFAULT_EXPIRY_DAYS,
    output_path: Path | str | None = None,
    now: datetime | str | None = None,
) -> ScarPreflightSynthesisReport:
    """Cluster recurring scars into deduplicated, expiring preflight check specs."""
    if isinstance(min_occurrences, bool) or not isinstance(min_occurrences, int) or min_occurrences < 1:
        raise ValueError(f"min_occurrences must be an int >= 1, got {min_occurrences!r}")
    if isinstance(expiry_days, bool) or not isinstance(expiry_days, int) or expiry_days < 1:
        raise ValueError(f"expiry_days must be an int >= 1, got {expiry_days!r}")

    now_dt = _utc_now(now)
    created_iso = _format_iso_utc(now_dt)
    expiry_iso = _format_iso_utc(now_dt + timedelta(days=expiry_days))

    clusters: dict[str, dict[str, Any]] = {}
    total_scars_seen = 0

    for raw in scars:
        mapping = _scar_to_mapping(raw)
        if mapping is None:
            continue
        total_scars_seen += 1

        existing_expiry = _parse_iso_utc(mapping.get("expiry_utc"))
        if existing_expiry is not None and existing_expiry <= now_dt:
            continue

        pattern = _extract_field(mapping, "pattern", "pattern_or_ast_predicate", "signature", "command")
        title = _extract_field(mapping, "title", "summary", "reason", "message")
        if not pattern and not title:
            continue
        if not pattern:
            pattern = title
        if not title:
            title = f"Recurring scar: {pattern[:72]}"

        language = _extract_field(mapping, "language", "lang") or "generic"
        severity = _extract_field(mapping, "severity", "level") or "medium"
        scar_id = _extract_field(mapping, "scar_id", "id", "rule_id")
        cluster_key = _build_cluster_key(pattern, language, title)

        entry = clusters.get(cluster_key)
        if entry is None:
            clusters[cluster_key] = {
                "cluster_key": cluster_key,
                "title": title,
                "pattern": pattern,
                "language": _normalize_token(language) or "generic",
                "severity": _normalize_token(severity) or "medium",
                "occurrences": 1,
                "scar_ids": [scar_id] if scar_id else [],
            }
        else:
            entry["occurrences"] += 1
            entry["severity"] = _pick_higher_severity(entry["severity"], severity)
            if scar_id and scar_id not in entry["scar_ids"]:
                entry["scar_ids"].append(scar_id)

    specs_list: list[PreflightCheckSpec] = []
    for cluster_key in sorted(clusters):
        entry = clusters[cluster_key]
        if entry["occurrences"] < min_occurrences:
            continue
        sample_ids = tuple(sorted(entry["scar_ids"])[:5])
        reason = (
            f"Auto-synthesized from {entry['occurrences']} recurring scar(s) "
            f"matching cluster '{cluster_key}'."
        )
        specs_list.append(
            PreflightCheckSpec(
                check_id=_build_check_id(cluster_key),
                cluster_key=cluster_key,
                title=entry["title"],
                pattern=entry["pattern"],
                language=entry["language"],
                severity=entry["severity"],
                occurrences=entry["occurrences"],
                sample_scar_ids=sample_ids,
                reason=reason,
                expiry_utc=expiry_iso,
                created_at_utc=created_iso,
            )
        )

    persisted_path: str | None = None
    report = ScarPreflightSynthesisReport(
        specs=tuple(specs_list),
        total_scars_seen=total_scars_seen,
        clusters_evaluated=len(clusters),
        persisted_path=None,
        generated_at_utc=created_iso,
    )

    if output_path is not None:
        out_path = Path(output_path)
        persisted_path = str(out_path)
        report = ScarPreflightSynthesisReport(
            specs=report.specs,
            total_scars_seen=report.total_scars_seen,
            clusters_evaluated=report.clusters_evaluated,
            persisted_path=persisted_path,
            generated_at_utc=report.generated_at_utc,
        )
        atomic_write_json(out_path, report.to_dict())

    return report


def _load_target_text(target_text_or_path: str | Path) -> str:
    if isinstance(target_text_or_path, Path):
        return target_text_or_path.read_text(encoding="utf-8", errors="replace")
    return target_text_or_path


def _pattern_matches(pattern: str, text: str) -> bool:
    if not pattern:
        return False
    try:
        return re.search(pattern, text, re.IGNORECASE) is not None
    except re.error:
        return pattern.lower() in text.lower()


def evaluate_preflight_checks(
    specs: Sequence[PreflightCheckSpec | Mapping[str, Any]],
    target_text_or_path: str | Path,
    *,
    now: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """Evaluate active (non-expired) preflight specs against text or a file path."""
    now_dt = _utc_now(now)
    text = _load_target_text(target_text_or_path)
    triggered: list[dict[str, Any]] = []

    for raw_spec in specs:
        spec = (
            raw_spec
            if isinstance(raw_spec, PreflightCheckSpec)
            else PreflightCheckSpec.from_dict(raw_spec)
        )
        expiry_dt = _parse_iso_utc(spec.expiry_utc)
        if expiry_dt is not None and expiry_dt <= now_dt:
            continue
        if _pattern_matches(spec.pattern, text):
            triggered.append(
                {
                    "check_id": spec.check_id,
                    "cluster_key": spec.cluster_key,
                    "title": spec.title,
                    "severity": spec.severity,
                    "reason": spec.reason,
                    "expiry_utc": spec.expiry_utc,
                    "matched_pattern": spec.pattern,
                }
            )

    return triggered


__all__ = [
    "DEFAULT_EXPIRY_DAYS",
    "DEFAULT_MIN_OCCURRENCES",
    "SCHEMA_VERSION",
    "PreflightCheckSpec",
    "ScarPreflightSynthesisReport",
    "evaluate_preflight_checks",
    "synthesize_preflight_checks",
]
