"""Live Wave-Telemetry Curve Monitor & Automatic Reopen Trigger Evaluator.

Ingests live wave telemetry (OpenRouter ``:floor`` cost/1M, native Blood hook
latency ms, capability-ledger live flags, throughput deltas) and reuses
:class:`fractalpus.reopen_radar.registry.ReopenRadarRegistry` to evaluate every
``dormant`` hypothesis in ``.ops/reopen_radar.jsonl``.

When quantitative triggers are satisfied, hypotheses transition from
``dormant`` to ``reopened_for_trial`` and concrete :class:`ReopenUnlockReceipt`
records are emitted citing the exact telemetry measurements that crossed each
threshold.

Designed as a pure-stdlib, callable entrypoint for ``wave closeout`` and
``autopilot`` telemetry ticks.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.reopen_radar.blast_radius_scorer import rank_unlock_receipts
from fractalpus.reopen_radar.models import (
    DEFAULT_STORE_REL,
    EvaluationReport,
    TriggerReceipt,
    utc_now_iso,
)
from fractalpus.reopen_radar.registry import ReopenRadarRegistry
from fractalpus.reopen_radar.telemetry import collect_telemetry_snapshot

_SCALAR_TYPES = (int, float, bool, str)
DEFAULT_STALENESS_DECAY_SECONDS = 86400.0
_TIMESTAMP_KEYS = (
    "telemetry_timestamp_utc",
    "timestamp_utc",
    "observed_at_utc",
    "captured_at_utc",
    "recorded_at_utc",
)
_AGE_KEYS = (
    "telemetry_age_seconds",
    "age_seconds",
    "signal_age_seconds",
)
_FINGERPRINT_KEYS = (
    "root_cause_fingerprint",
    "commit_fingerprint",
    "root_cause",
    "commit_sha",
    "candidate_sha",
    "head_sha",
    "sha",
    "failure_reason",
    "scar_id",
)


def _collapse_ws_lower(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


def normalize_trigger_fingerprint(
    source: Mapping[str, Any] | str,
    *,
    commit_sha: str = "",
    hypothesis_id: str = "",
) -> str:
    """Compute a deterministic SHA-256 fingerprint for trigger deduplication."""
    parts: list[str] = []
    hid = _collapse_ws_lower(hypothesis_id)
    if hid:
        parts.append(f"hid={hid}")

    if isinstance(source, Mapping):
        for key in _FINGERPRINT_KEYS:
            val = source.get(key)
            if val is not None and str(val).strip():
                norm = _collapse_ws_lower(val)
                if key in {"commit_sha", "candidate_sha", "head_sha", "sha"} and len(norm) > 12:
                    norm = norm[:12]
                parts.append(f"{key}={norm}")
        if not parts and source:
            for key in sorted(str(k) for k in source):
                val = source[key]
                if _is_scalar(val):
                    parts.append(f"{_collapse_ws_lower(key)}={_collapse_ws_lower(val)}")
    else:
        norm = _collapse_ws_lower(source)
        if norm:
            parts.append(f"cause={norm}")

    sha = _collapse_ws_lower(commit_sha)
    if sha:
        parts.append(f"commit={sha[:12]}")

    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return digest[:16]


def parse_telemetry_timestamp_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp string; return ``None`` if malformed."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_telemetry_stale(
    telemetry: Mapping[str, Any] | None,
    *,
    now_utc: str,
    max_age_seconds: float | None = None,
    require_timestamp: bool = False,
) -> tuple[bool, str]:
    """Fail-closed staleness decay check for wave telemetry payloads.

    Returns ``(is_stale, reason)``. Malformed timestamps/ages or values beyond
    ``max_age_seconds`` fail closed as stale.
    """
    if max_age_seconds is not None and (
        not math.isfinite(max_age_seconds) or max_age_seconds <= 0
    ):
        return True, "invalid_decay_window"

    data = telemetry if isinstance(telemetry, Mapping) else {}
    now_dt = parse_telemetry_timestamp_utc(now_utc) or datetime.now(timezone.utc)

    has_signal = False
    for age_key in _AGE_KEYS:
        if age_key in data and data[age_key] is not None:
            has_signal = True
            if isinstance(data[age_key], bool):
                return True, f"malformed_age:{age_key}"
            try:
                age = float(data[age_key])
            except (TypeError, ValueError):
                return True, f"malformed_age:{age_key}"
            if not math.isfinite(age) or age < 0:
                return True, f"invalid_age:{age_key}"
            if max_age_seconds is not None and age > max_age_seconds:
                return True, f"stale_age:{age_key}"

    for ts_key in _TIMESTAMP_KEYS:
        if ts_key in data and data[ts_key] is not None:
            has_signal = True
            ts_dt = parse_telemetry_timestamp_utc(data[ts_key])
            if ts_dt is None:
                return True, f"malformed_timestamp:{ts_key}"
            age = (now_dt - ts_dt).total_seconds()
            if max_age_seconds is not None and age > max_age_seconds:
                return True, f"stale_timestamp:{ts_key}"

    if require_timestamp and not has_signal:
        return True, "missing_timestamp"

    return False, ""


def _is_scalar(value: Any) -> bool:
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return isinstance(value, _SCALAR_TYPES)


def _format_value(value: Any, unit: str) -> str:
    if isinstance(value, bool):
        return str(value)
    if unit:
        return f"{value}{unit}"
    return str(value)


def _format_condition_citation(entry: Mapping[str, Any]) -> str:
    """Render a concise human-auditable citation for a crossed condition."""
    key = str(entry.get("metric_key", ""))
    op = str(entry.get("operator", ""))
    unit = str(entry.get("unit", "") or "")
    actual_str = _format_value(entry.get("actual"), unit)
    threshold_str = _format_value(entry.get("threshold"), unit)
    return f"{key}: {actual_str} {op} {threshold_str}"


def _read_telemetry_payload(path: Path) -> dict[str, Any] | None:
    """Read a JSON object or last JSONL object from ``path``.

    Missing or malformed files fail closed as ``None`` without fabricating data.
    """
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return None
    if path.suffix.lower() == ".jsonl":
        merged: dict[str, Any] = {}
        found = False
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                merged.update(obj)
                found = True
        return merged if found else None
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        return None
    return raw if isinstance(raw, dict) else None


def normalize_wave_telemetry(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Flatten structured wave telemetry into canonical scalar metric keys.

    Recognizes:
    - OpenRouter ``:floor`` cost/1M (``openrouter_floor``, ``inference_cost_per_1m``,
      ``cost_per_1m``)
    - Native Blood hook latency ms (``blood_hook``, ``hook_latency_ms``,
      ``blood_hook_latency_ms``)
    - Capability-ledger live flags (``capabilities``, ``capability_flags``,
      ``capability_live_flags``)
    - Throughput deltas (``throughput``, ``throughput_delta``,
      ``throughput_delta_pct``)
    - Nested ``metrics`` and ``subsystems`` mappings
    - Direct top-level scalar fields
    """
    if not payload:
        return {}

    flat: dict[str, Any] = {}

    for key, val in payload.items():
        skey = str(key)
        if skey.startswith("_"):
            continue
        if _is_scalar(val):
            flat[skey] = val
            continue
        if not isinstance(val, Mapping):
            continue

        if skey == "metrics":
            for mk, mv in val.items():
                if _is_scalar(mv):
                    flat[str(mk)] = mv
        elif skey == "openrouter_floor":
            for field in ("cost_per_1m", "cost_per_1m_usd", "inference_cost_per_1m"):
                if field in val and _is_scalar(val[field]):
                    flat[field] = val[field]
                    flat.setdefault("openrouter_floor_cost_per_1m", val[field])
                    flat.setdefault("inference_cost_per_1m", val[field])
        elif skey == "blood_hook":
            if "latency_ms" in val and _is_scalar(val["latency_ms"]):
                flat["blood_hook_latency_ms"] = val["latency_ms"]
                flat.setdefault("hook_latency_ms", val["latency_ms"])
            for mk, mv in val.items():
                if mk != "latency_ms" and _is_scalar(mv):
                    flat[f"blood_hook_{mk}"] = mv
        elif skey in {"capabilities", "capability_flags", "capability_live_flags"}:
            for cap_name, is_live in val.items():
                if _is_scalar(is_live):
                    cname = str(cap_name).strip()
                    if cname:
                        flat[cname] = is_live
                        flat.setdefault(f"capability_{cname}_live", is_live)
        elif skey == "throughput":
            if "delta" in val and _is_scalar(val["delta"]):
                flat["throughput_delta"] = val["delta"]
            if "delta_pct" in val and _is_scalar(val["delta_pct"]):
                flat["throughput_delta_pct"] = val["delta_pct"]
            for mk, mv in val.items():
                if mk not in {"delta", "delta_pct"} and _is_scalar(mv):
                    flat[f"throughput_{mk}"] = mv
        elif skey == "subsystems":
            for sub_name, sub_metrics in val.items():
                if not isinstance(sub_metrics, Mapping):
                    continue
                prefix = str(sub_name).strip()
                if not prefix:
                    continue
                for mk, mv in sub_metrics.items():
                    if _is_scalar(mv):
                        flat[f"{prefix}_{mk}"] = mv
                        flat[f"{prefix}.{mk}"] = mv

    # Mirror well-known aliases only when canonical keys are present.
    if "openrouter_floor_cost_per_1m" in flat and "inference_cost_per_1m" not in flat:
        flat["inference_cost_per_1m"] = flat["openrouter_floor_cost_per_1m"]
    if "cost_per_1m" in flat and "inference_cost_per_1m" not in flat:
        flat["inference_cost_per_1m"] = flat["cost_per_1m"]
    if "blood_hook_latency_ms" in flat and "hook_latency_ms" not in flat:
        flat["hook_latency_ms"] = flat["blood_hook_latency_ms"]

    return flat


def collect_wave_telemetry(
    repo_root: Path,
    *,
    wave_telemetry: Mapping[str, Any] | None = None,
    telemetry_path: str | Path | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Merge live repo telemetry with optional wave-closeout telemetry signals."""
    root = Path(repo_root).resolve()
    merged_overrides: dict[str, Any] = {}
    extra_sources: list[str] = []

    if telemetry_path is not None:
        tpath = Path(telemetry_path)
        if not tpath.is_absolute():
            tpath = (root / tpath).resolve()
        file_payload = _read_telemetry_payload(tpath)
        if file_payload is not None:
            merged_overrides.update(normalize_wave_telemetry(file_payload))
            try:
                rel = str(tpath.relative_to(root)).replace("\\", "/")
            except ValueError:
                rel = tpath.name
            extra_sources.append(rel)

    if wave_telemetry:
        merged_overrides.update(normalize_wave_telemetry(wave_telemetry))
        extra_sources.append("wave_telemetry")

    if overrides:
        for key, value in overrides.items():
            if isinstance(value, float) and not math.isfinite(value):
                continue
            merged_overrides[str(key)] = value

    snapshot, base_sources = collect_telemetry_snapshot(
        root,
        overrides=merged_overrides or None,
    )
    all_sources = tuple(sorted(set(base_sources) | set(extra_sources)))
    return snapshot, all_sources


@dataclass(frozen=True)
class ReopenUnlockReceipt:
    """Verifiable unlock receipt citing exact telemetry measurements crossed."""

    receipt_id: str
    hypothesis_id: str
    evaluated_at_utc: str
    previous_status: str
    new_status: str
    matched_conditions: tuple[dict[str, Any], ...]
    measurements: dict[str, Any]
    evidence_citations: tuple[str, ...]
    source_paths: tuple[str, ...]
    summary: str
    wave_id: str | None = None

    @classmethod
    def from_trigger_receipt(
        cls,
        receipt: TriggerReceipt,
        *,
        wave_id: str | None = None,
        extra_sources: tuple[str, ...] = (),
    ) -> ReopenUnlockReceipt:
        measurements = {
            str(entry["metric_key"]): entry.get("actual")
            for entry in receipt.matched_conditions
            if "metric_key" in entry
        }
        citations = tuple(
            _format_condition_citation(entry) for entry in receipt.matched_conditions
        )
        sources = tuple(sorted(set(receipt.source_paths) | set(extra_sources)))
        citation_text = "; ".join(citations)
        summary = receipt.summary
        if citation_text:
            summary = f"{summary} [{citation_text}]"
        return cls(
            receipt_id=receipt.receipt_id,
            hypothesis_id=receipt.hypothesis_id,
            evaluated_at_utc=receipt.evaluated_at_utc,
            previous_status=receipt.previous_status,
            new_status=receipt.new_status,
            matched_conditions=receipt.matched_conditions,
            measurements=measurements,
            evidence_citations=citations,
            source_paths=sources,
            summary=summary,
            wave_id=wave_id,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "hypothesis_id": self.hypothesis_id,
            "evaluated_at_utc": self.evaluated_at_utc,
            "previous_status": self.previous_status,
            "new_status": self.new_status,
            "matched_conditions": list(self.matched_conditions),
            "measurements": dict(self.measurements),
            "evidence_citations": list(self.evidence_citations),
            "source_paths": list(self.source_paths),
            "summary": self.summary,
            "wave_id": self.wave_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReopenUnlockReceipt:
        if not isinstance(data, Mapping):
            raise TypeError("ReopenUnlockReceipt payload must be a mapping")
        receipt_id = str(data.get("receipt_id") or "").strip()
        hypothesis_id = str(data.get("hypothesis_id") or "").strip()
        evaluated_at_utc = str(data.get("evaluated_at_utc") or "").strip()
        if not receipt_id or not hypothesis_id or not evaluated_at_utc:
            raise ValueError(
                "ReopenUnlockReceipt requires non-empty receipt_id, hypothesis_id, and evaluated_at_utc"
            )
        raw_conditions = data.get("matched_conditions")
        matched_conditions: tuple[dict[str, Any], ...] = (
            tuple(dict(item) for item in raw_conditions if isinstance(item, Mapping))
            if isinstance(raw_conditions, (list, tuple))
            else ()
        )
        raw_measurements = data.get("measurements")
        measurements = (
            dict(raw_measurements) if isinstance(raw_measurements, Mapping) else {}
        )
        return cls(
            receipt_id=receipt_id,
            hypothesis_id=hypothesis_id,
            evaluated_at_utc=evaluated_at_utc,
            previous_status=str(data.get("previous_status", "dormant")),
            new_status=str(data.get("new_status", "reopened_for_trial")),
            matched_conditions=matched_conditions,
            measurements=measurements,
            evidence_citations=tuple(str(c) for c in (data.get("evidence_citations") or ())),
            source_paths=tuple(str(p) for p in (data.get("source_paths") or ())),
            summary=str(data.get("summary", "")),
            wave_id=str(data["wave_id"]) if data.get("wave_id") is not None else None,
        )


@dataclass(frozen=True)
class WaveTelemetryEvaluation:
    """Result of evaluating dormant Reopen Radar hypotheses against wave telemetry."""

    report: EvaluationReport
    unlock_receipts: tuple[ReopenUnlockReceipt, ...]
    quarantined_lines: int
    telemetry_sources: tuple[str, ...]
    wave_id: str | None = None
    dedup_suppressed_count: int = 0
    stale_suppressed: bool = False
    suppression_reason: str = ""
    blast_radius_scores: tuple[dict[str, Any], ...] = ()

    @property
    def reopened_count(self) -> int:
        return self.report.reopened_count

    @property
    def reopened_ids(self) -> tuple[str, ...]:
        return self.report.reopened_ids

    @property
    def dormant_checked(self) -> int:
        return self.report.dormant_checked

    def to_dict(self) -> dict[str, Any]:
        payload = self.report.to_dict()
        payload.update(
            {
                "unlock_receipts": [r.to_dict() for r in self.unlock_receipts],
                "quarantined_lines": self.quarantined_lines,
                "telemetry_sources": list(self.telemetry_sources),
                "wave_id": self.wave_id,
                "dedup_suppressed_count": self.dedup_suppressed_count,
                "stale_suppressed": self.stale_suppressed,
                "suppression_reason": self.suppression_reason,
                "blast_radius_scores": list(self.blast_radius_scores),
            }
        )
        return payload


class TriggerEvaluator:
    """Evaluates dormant ``.ops/reopen_radar.jsonl`` hypotheses on wave telemetry."""

    def __init__(
        self,
        repo_root: Path,
        *,
        store_path: str | Path | None = None,
        staleness_decay_seconds: float | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.store_path = store_path or DEFAULT_STORE_REL
        self.staleness_decay_seconds = staleness_decay_seconds
        self._seen_fingerprints: set[str] = set()

    def evaluate(
        self,
        *,
        wave_telemetry: Mapping[str, Any] | None = None,
        telemetry_path: str | Path | None = None,
        overrides: Mapping[str, Any] | None = None,
        wave_id: str | None = None,
        dry_run: bool = False,
        now_utc: str | None = None,
        staleness_decay_seconds: float | None = None,
        require_telemetry_timestamp: bool = False,
    ) -> WaveTelemetryEvaluation:
        """Ingest wave telemetry, evaluate dormant hypotheses, emit unlock receipts."""
        evaluated_at = now_utc or utc_now_iso()
        decay_window = (
            staleness_decay_seconds
            if staleness_decay_seconds is not None
            else self.staleness_decay_seconds
        )
        snapshot, all_sources = collect_wave_telemetry(
            self.repo_root,
            wave_telemetry=wave_telemetry,
            telemetry_path=telemetry_path,
            overrides=overrides,
        )

        # Fail-closed staleness decay check on wave telemetry signals.
        staleness_source: dict[str, Any] = {}
        staleness_source.update(snapshot)
        if isinstance(wave_telemetry, Mapping):
            staleness_source.update(wave_telemetry)
        if isinstance(overrides, Mapping):
            staleness_source.update(overrides)
        stale, reason = is_telemetry_stale(
            staleness_source,
            now_utc=evaluated_at,
            max_age_seconds=decay_window,
            require_timestamp=require_telemetry_timestamp,
        )
        if stale:
            empty_report = EvaluationReport(
                evaluated_at_utc=evaluated_at,
                store_path=str(self.store_path),
                total_hypotheses=0,
                dormant_checked=0,
                reopened_count=0,
                reopened_ids=(),
                receipts=(),
                alerts=(),
                telemetry_keys=tuple(sorted(snapshot.keys())),
                telemetry_sources=all_sources,
                dry_run=dry_run,
            )
            return WaveTelemetryEvaluation(
                report=empty_report,
                unlock_receipts=(),
                quarantined_lines=0,
                telemetry_sources=all_sources,
                wave_id=wave_id,
                stale_suppressed=True,
                suppression_reason=reason,
            )

        registry = ReopenRadarRegistry(
            store_path=self.store_path,
            repo_root=self.repo_root,
        )
        report = registry.evaluate(
            metrics=snapshot,
            repo_root=self.repo_root,
            dry_run=dry_run,
            now_utc=evaluated_at,
        )

        unlock_receipts: list[ReopenUnlockReceipt] = []
        dedup_suppressed = 0
        for receipt in report.receipts:
            fp_source: dict[str, Any] = dict(staleness_source)
            fp_source["root_cause"] = receipt.summary
            fp = normalize_trigger_fingerprint(
                fp_source,
                hypothesis_id=receipt.hypothesis_id,
            )
            if fp in self._seen_fingerprints:
                dedup_suppressed += 1
                continue
            self._seen_fingerprints.add(fp)
            unlock_receipts.append(
                ReopenUnlockReceipt.from_trigger_receipt(
                    receipt,
                    wave_id=wave_id,
                    extra_sources=all_sources,
                )
            )

        ranked_scores = tuple(
            s.to_dict()
            for s in rank_unlock_receipts(unlock_receipts, now_utc=evaluated_at)
        )
        return WaveTelemetryEvaluation(
            report=report,
            unlock_receipts=tuple(unlock_receipts),
            quarantined_lines=registry.quarantined_lines,
            telemetry_sources=all_sources,
            wave_id=wave_id,
            dedup_suppressed_count=dedup_suppressed,
            blast_radius_scores=ranked_scores,
        )


def evaluate_wave_telemetry(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
    wave_telemetry: Mapping[str, Any] | None = None,
    telemetry_path: str | Path | None = None,
    overrides: Mapping[str, Any] | None = None,
    wave_id: str | None = None,
    dry_run: bool = False,
    now_utc: str | None = None,
    staleness_decay_seconds: float | None = None,
    require_telemetry_timestamp: bool = False,
) -> WaveTelemetryEvaluation:
    """Callable entrypoint for ``wave closeout`` and ``autopilot`` telemetry ticks."""
    evaluator = TriggerEvaluator(
        repo_root,
        store_path=store_path,
        staleness_decay_seconds=staleness_decay_seconds,
    )
    return evaluator.evaluate(
        wave_telemetry=wave_telemetry,
        telemetry_path=telemetry_path,
        overrides=overrides,
        wave_id=wave_id,
        dry_run=dry_run,
        now_utc=now_utc,
        staleness_decay_seconds=staleness_decay_seconds,
        require_telemetry_timestamp=require_telemetry_timestamp,
    )


__all__ = [
    "DEFAULT_STALENESS_DECAY_SECONDS",
    "ReopenUnlockReceipt",
    "TriggerEvaluator",
    "WaveTelemetryEvaluation",
    "collect_wave_telemetry",
    "evaluate_wave_telemetry",
    "is_telemetry_stale",
    "normalize_trigger_fingerprint",
    "normalize_wave_telemetry",
    "parse_telemetry_timestamp_utc",
]
