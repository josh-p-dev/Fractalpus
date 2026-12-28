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

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from fractalpus.reopen_radar.models import (
    DEFAULT_STORE_REL,
    EvaluationReport,
    TriggerReceipt,
    utc_now_iso,
)
from fractalpus.reopen_radar.registry import ReopenRadarRegistry
from fractalpus.reopen_radar.telemetry import collect_telemetry_snapshot

_SCALAR_TYPES = (int, float, bool, str)


def _is_scalar(value: Any) -> bool:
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
                rel = str(tpath)
            extra_sources.append(rel)

    if wave_telemetry:
        merged_overrides.update(normalize_wave_telemetry(wave_telemetry))
        extra_sources.append("wave_telemetry")

    if overrides:
        for key, value in overrides.items():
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
        return cls(
            receipt_id=str(data["receipt_id"]),
            hypothesis_id=str(data["hypothesis_id"]),
            evaluated_at_utc=str(data["evaluated_at_utc"]),
            previous_status=str(data.get("previous_status", "dormant")),
            new_status=str(data.get("new_status", "reopened_for_trial")),
            matched_conditions=tuple(data.get("matched_conditions") or ()),
            measurements=dict(data.get("measurements") or {}),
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
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.store_path = store_path or DEFAULT_STORE_REL

    def evaluate(
        self,
        *,
        wave_telemetry: Mapping[str, Any] | None = None,
        telemetry_path: str | Path | None = None,
        overrides: Mapping[str, Any] | None = None,
        wave_id: str | None = None,
        dry_run: bool = False,
        now_utc: str | None = None,
    ) -> WaveTelemetryEvaluation:
        """Ingest wave telemetry, evaluate dormant hypotheses, emit unlock receipts."""
        evaluated_at = now_utc or utc_now_iso()
        snapshot, all_sources = collect_wave_telemetry(
            self.repo_root,
            wave_telemetry=wave_telemetry,
            telemetry_path=telemetry_path,
            overrides=overrides,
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
        unlock_receipts = tuple(
            ReopenUnlockReceipt.from_trigger_receipt(
                receipt,
                wave_id=wave_id,
                extra_sources=all_sources,
            )
            for receipt in report.receipts
        )
        return WaveTelemetryEvaluation(
            report=report,
            unlock_receipts=unlock_receipts,
            quarantined_lines=registry.quarantined_lines,
            telemetry_sources=all_sources,
            wave_id=wave_id,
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
) -> WaveTelemetryEvaluation:
    """Callable entrypoint for ``wave closeout`` and ``autopilot`` telemetry ticks."""
    evaluator = TriggerEvaluator(repo_root, store_path=store_path)
    return evaluator.evaluate(
        wave_telemetry=wave_telemetry,
        telemetry_path=telemetry_path,
        overrides=overrides,
        wave_id=wave_id,
        dry_run=dry_run,
        now_utc=now_utc,
    )


__all__ = [
    "ReopenUnlockReceipt",
    "TriggerEvaluator",
    "WaveTelemetryEvaluation",
    "collect_wave_telemetry",
    "evaluate_wave_telemetry",
    "normalize_wave_telemetry",
]
