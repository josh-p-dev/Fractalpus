"""Unified multi-source token and API-equivalent spend harvester.

Reads raw usage records from:
1. Antigravity JSONL transcripts
2. ``.ops/peer_review_ledger.jsonl``
3. OpenRouter DeepSeek receipts
4. ``.ops/jev_receipts.jsonl``
5. ``.ops/capability_ledger.jsonl`` (``$0`` Blood/SmartScript share)

Every normalized event is tagged with ``measurement_basis``:
- ``"measured"`` when exact token counts or provider-reported cost are present.
- ``"estimated_from_chars"`` when token counts are derived from character length.

Pricing is applied strictly from a caller-provided dated pricing snapshot
(``Path | str | Mapping``). Missing model rates are never fabricated: those
events are marked ``unpriced: True`` and ``cost_usd: None``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.config_loader import (
    MODEL_SLUG_GEMINI_HELIUM_LOW,
    MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
    MODEL_SLUG_GPT_6_3_ASTRA,
    MODEL_SLUG_JEV_1_16_0,
)

SOURCE_ANTIGRAVITY_TRANSCRIPT = "antigravity_transcript"
SOURCE_PEER_REVIEW = "peer_review_ledger"
SOURCE_OPENROUTER_DEEPSEEK = "openrouter_deepseek"
SOURCE_JEV_RECEIPTS = "jev_receipts"
SOURCE_CAPABILITY_LEDGER = "capability_ledger"

MEASUREMENT_MEASURED = "measured"
MEASUREMENT_ESTIMATED = "estimated_from_chars"

DEFAULT_CHARS_PER_TOKEN = 4.0

KNOWN_MODEL_SLUGS: tuple[str, ...] = (
    MODEL_SLUG_GEMINI_HELIUM_LOW,
    MODEL_SLUG_GEMINI_HELIUM_MEDIUM,
    MODEL_SLUG_GPT_6_3_ASTRA,
    MODEL_SLUG_JEV_1_16_0,
)


@dataclass(frozen=True)
class HarvestPaths:
    """Optional input file locations for a harvest run."""

    transcripts: tuple[Path, ...] = ()
    peer_review_ledger: Path | None = None
    openrouter_receipts: tuple[Path, ...] = ()
    jev_receipts: Path | None = None
    capability_ledger: Path | None = None


@dataclass(frozen=True)
class PricingSnapshot:
    """Dated per-model pricing table (USD per 1M tokens or per call)."""

    snapshot_date: str
    models: Mapping[str, Mapping[str, Any]]
    currency: str = "USD"

    @classmethod
    def from_input(cls, source: Path | str | Mapping[str, Any]) -> PricingSnapshot:
        """Load a pricing snapshot from a JSON path or in-memory mapping."""
        if isinstance(source, Mapping):
            raw: Mapping[str, Any] = source
        else:
            path = Path(source)
            raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            msg = "Pricing snapshot must be a JSON object/mapping"
            raise TypeError(msg)
        snapshot_date = str(
            raw.get("pricing_snapshot_date")
            or raw.get("snapshot_date")
            or raw.get("date")
            or "unknown"
        )
        models_raw = raw.get("models")
        if models_raw is None:
            models_raw = {
                k: v
                for k, v in raw.items()
                if isinstance(v, Mapping) and k not in {"metadata", "notes"}
            }
        if not isinstance(models_raw, Mapping):
            msg = "Pricing snapshot 'models' must be a mapping"
            raise TypeError(msg)
        normalized_models: dict[str, dict[str, Any]] = {}
        for model_name, rate in models_raw.items():
            if isinstance(rate, Mapping):
                normalized_models[str(model_name)] = dict(rate)
        currency = str(raw.get("currency") or "USD")
        return cls(
            snapshot_date=snapshot_date,
            models=normalized_models,
            currency=currency,
        )

    def lookup(self, model: str | None) -> Mapping[str, Any] | None:
        if not model:
            return None
        if model in self.models:
            return self.models[model]
        lowered = model.lower()
        for key, value in self.models.items():
            if key.lower() == lowered:
                return value
        return None


def _as_non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return round(value)
    return None


def _as_non_negative_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        if math.isfinite(fval) and fval >= 0.0:
            return fval
    return None


def _estimate_tokens_from_text(text: str, chars_per_token: float = DEFAULT_CHARS_PER_TOKEN) -> int:
    if not text:
        return 0
    return max(1, math.ceil(len(text) / chars_per_token))


def _read_jsonl(path: Path | None) -> tuple[list[dict[str, Any]], int]:
    """Read valid JSON object lines from ``path``; return ``(records, skipped_lines)``."""
    if path is None or not path.exists() or not path.is_file():
        return [], 0
    records: list[dict[str, Any]] = []
    skipped = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                skipped += 1
                continue
            if not isinstance(parsed, dict):
                skipped += 1
                continue
            records.append(parsed)
    return records, skipped


def _extract_tokens_and_basis(
    record: Mapping[str, Any],
    *,
    input_keys: Sequence[str] = ("input_tokens", "prompt_tokens", "tokens_in"),
    output_keys: Sequence[str] = ("output_tokens", "completion_tokens", "tokens_out"),
    text_in_keys: Sequence[str] = ("prompt", "input", "request_text"),
    text_out_keys: Sequence[str] = ("response", "output", "content", "text"),
) -> tuple[int, int, str]:
    usage = record.get("usage") if isinstance(record.get("usage"), Mapping) else {}
    tokens_in: int | None = None
    tokens_out: int | None = None

    for key in input_keys:
        tokens_in = _as_non_negative_int(record.get(key))
        if tokens_in is None and usage:
            tokens_in = _as_non_negative_int(usage.get(key))
        if tokens_in is not None:
            break

    for key in output_keys:
        tokens_out = _as_non_negative_int(record.get(key))
        if tokens_out is None and usage:
            tokens_out = _as_non_negative_int(usage.get(key))
        if tokens_out is not None:
            break

    if tokens_in is not None or tokens_out is not None:
        return tokens_in or 0, tokens_out or 0, MEASUREMENT_MEASURED

    est_in = 0
    est_out = 0
    for key in text_in_keys:
        val = record.get(key)
        if isinstance(val, str) and val:
            est_in += _estimate_tokens_from_text(val)
    for key in text_out_keys:
        val = record.get(key)
        if isinstance(val, str) and val:
            est_out += _estimate_tokens_from_text(val)
    return est_in, est_out, MEASUREMENT_ESTIMATED


def _price_event(
    *,
    model: str | None,
    input_tokens: int,
    output_tokens: int,
    explicit_cost_usd: float | None,
    pricing: PricingSnapshot,
    is_zero_cost_local: bool = False,
) -> tuple[float | None, bool]:
    if is_zero_cost_local:
        return 0.0, False
    if explicit_cost_usd is not None:
        return round(explicit_cost_usd, 10), False
    rate = pricing.lookup(model)
    if rate is None:
        return None, True
    in_per_m = _as_non_negative_float(rate.get("input_per_1m_usd"))
    out_per_m = _as_non_negative_float(rate.get("output_per_1m_usd"))
    per_call = _as_non_negative_float(rate.get("per_call_usd"))
    if in_per_m is None and out_per_m is None and per_call is None:
        return None, True
    cost = (per_call or 0.0)
    if in_per_m is not None:
        cost += (input_tokens / 1_000_000.0) * in_per_m
    if out_per_m is not None:
        cost += (output_tokens / 1_000_000.0) * out_per_m
    return round(cost, 10), False


def _normalize_record(
    *,
    source: str,
    model: str | None,
    timestamp: str | None,
    input_tokens: int,
    output_tokens: int,
    measurement_basis: str,
    explicit_cost_usd: float | None,
    pricing: PricingSnapshot,
    is_zero_cost_local: bool = False,
    record_id: str | None = None,
) -> dict[str, Any]:
    cost_usd, unpriced = _price_event(
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        explicit_cost_usd=explicit_cost_usd,
        pricing=pricing,
        is_zero_cost_local=is_zero_cost_local,
    )
    event: dict[str, Any] = {
        "cost_usd": cost_usd,
        "input_tokens": input_tokens,
        "measurement_basis": measurement_basis,
        "model": model or "unknown",
        "output_tokens": output_tokens,
        "record_id": record_id or "",
        "source": source,
        "timestamp": timestamp or "",
        "total_tokens": input_tokens + output_tokens,
        "unpriced": unpriced,
        "zero_cost_local": is_zero_cost_local,
    }
    return event


def _harvest_transcripts(
    paths: Iterable[Path], pricing: PricingSnapshot
) -> tuple[list[dict[str, Any]], int]:
    events: list[dict[str, Any]] = []
    skipped = 0
    for path in paths:
        records, file_skipped = _read_jsonl(path)
        skipped += file_skipped
        for idx, rec in enumerate(records):
            model = str(rec.get("model") or rec.get("model_slug") or "") or None
            ts = str(rec.get("timestamp") or rec.get("created_at") or "") or None
            explicit_cost = _as_non_negative_float(rec.get("cost_usd"))
            tokens_in, tokens_out, basis = _extract_tokens_and_basis(rec)
            if explicit_cost is not None and basis == MEASUREMENT_ESTIMATED and (tokens_in + tokens_out) == 0:
                basis = MEASUREMENT_MEASURED
            events.append(
                _normalize_record(
                    source=SOURCE_ANTIGRAVITY_TRANSCRIPT,
                    model=model,
                    timestamp=ts,
                    input_tokens=tokens_in,
                    output_tokens=tokens_out,
                    measurement_basis=basis,
                    explicit_cost_usd=explicit_cost,
                    pricing=pricing,
                    record_id=str(rec.get("id") or f"{path.name}:{idx}"),
                )
            )
    return events, skipped


def _harvest_peer_reviews(
    path: Path | None, pricing: PricingSnapshot
) -> tuple[list[dict[str, Any]], int]:
    records, skipped = _read_jsonl(path)
    events: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        model = str(rec.get("model") or MODEL_SLUG_GPT_6_3_ASTRA)
        ts = str(rec.get("timestamp") or rec.get("created_utc") or "") or None
        explicit_cost = _as_non_negative_float(rec.get("cost_usd"))
        tokens_in, tokens_out, basis = _extract_tokens_and_basis(rec)
        if explicit_cost is not None and basis == MEASUREMENT_ESTIMATED and (tokens_in + tokens_out) == 0:
            basis = MEASUREMENT_MEASURED
        events.append(
            _normalize_record(
                source=SOURCE_PEER_REVIEW,
                model=model,
                timestamp=ts,
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                measurement_basis=basis,
                explicit_cost_usd=explicit_cost,
                pricing=pricing,
                record_id=str(rec.get("id") or rec.get("review_id") or f"peer_review:{idx}"),
            )
        )
    return events, skipped


def _harvest_openrouter(
    paths: Iterable[Path], pricing: PricingSnapshot
) -> tuple[list[dict[str, Any]], int]:
    events: list[dict[str, Any]] = []
    skipped = 0
    for path in paths:
        records, file_skipped = _read_jsonl(path)
        skipped += file_skipped
        for idx, rec in enumerate(records):
            model = str(rec.get("model") or "deepseek/deepseek-chat")
            ts = str(rec.get("timestamp") or rec.get("created_at") or "") or None
            usage = rec.get("usage") if isinstance(rec.get("usage"), Mapping) else {}
            explicit_cost = _as_non_negative_float(
                rec.get("cost_usd")
                if rec.get("cost_usd") is not None
                else (usage.get("cost") if usage else rec.get("cost"))
            )
            tokens_in, tokens_out, basis = _extract_tokens_and_basis(rec)
            if explicit_cost is not None and basis == MEASUREMENT_ESTIMATED and (tokens_in + tokens_out) == 0:
                basis = MEASUREMENT_MEASURED
            events.append(
                _normalize_record(
                    source=SOURCE_OPENROUTER_DEEPSEEK,
                    model=model,
                    timestamp=ts,
                    input_tokens=tokens_in,
                    output_tokens=tokens_out,
                    measurement_basis=basis,
                    explicit_cost_usd=explicit_cost,
                    pricing=pricing,
                    record_id=str(rec.get("id") or f"{path.name}:{idx}"),
                )
            )
    return events, skipped


def _harvest_jev(
    path: Path | None, pricing: PricingSnapshot
) -> tuple[list[dict[str, Any]], int]:
    records, skipped = _read_jsonl(path)
    events: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        model = str(rec.get("model") or MODEL_SLUG_JEV_1_16_0)
        ts = str(rec.get("timestamp") or rec.get("created_utc") or "") or None
        explicit_cost = _as_non_negative_float(rec.get("cost_usd"))
        tokens_in, tokens_out, basis = _extract_tokens_and_basis(rec)
        if explicit_cost is not None and basis == MEASUREMENT_ESTIMATED and (tokens_in + tokens_out) == 0:
            basis = MEASUREMENT_MEASURED
        events.append(
            _normalize_record(
                source=SOURCE_JEV_RECEIPTS,
                model=model,
                timestamp=ts,
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                measurement_basis=basis,
                explicit_cost_usd=explicit_cost,
                pricing=pricing,
                record_id=str(rec.get("id") or rec.get("receipt_id") or f"jev:{idx}"),
            )
        )
    return events, skipped


def _harvest_capabilities(
    path: Path | None, pricing: PricingSnapshot
) -> tuple[list[dict[str, Any]], int]:
    records, skipped = _read_jsonl(path)
    events: list[dict[str, Any]] = []
    for idx, rec in enumerate(records):
        cap_name = str(rec.get("capability") or rec.get("name") or rec.get("id") or "local_tool")
        ts = str(rec.get("timestamp") or rec.get("created_utc") or "") or None
        events.append(
            _normalize_record(
                source=SOURCE_CAPABILITY_LEDGER,
                model=cap_name,
                timestamp=ts,
                input_tokens=0,
                output_tokens=0,
                measurement_basis=MEASUREMENT_MEASURED,
                explicit_cost_usd=0.0,
                pricing=pricing,
                is_zero_cost_local=True,
                record_id=str(rec.get("id") or f"capability:{idx}"),
            )
        )
    return events, skipped


def build_cost_ledger(
    events: Sequence[Mapping[str, Any]],
    *,
    pricing: PricingSnapshot,
    skipped_lines: Mapping[str, int],
) -> dict[str, Any]:
    """Aggregate normalized cost events into a deterministic COST_LEDGER mapping."""
    total_events = len(events)
    measured_events = 0
    estimated_events = 0
    unpriced_events = 0
    zero_cost_events = 0
    total_input_tokens = 0
    total_output_tokens = 0
    total_cost_usd = 0.0

    by_source: dict[str, dict[str, Any]] = {}
    for event in events:
        src = str(event["source"])
        bucket = by_source.setdefault(
            src,
            {
                "cost_usd": 0.0,
                "estimated_events": 0,
                "events": 0,
                "input_tokens": 0,
                "measured_events": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "unpriced_events": 0,
                "zero_cost_events": 0,
            },
        )
        t_in = int(event["input_tokens"])
        t_out = int(event["output_tokens"])
        cost = event["cost_usd"]
        basis = str(event["measurement_basis"])

        bucket["events"] += 1
        bucket["input_tokens"] += t_in
        bucket["output_tokens"] += t_out
        bucket["total_tokens"] += t_in + t_out
        total_input_tokens += t_in
        total_output_tokens += t_out

        if basis == MEASUREMENT_MEASURED:
            measured_events += 1
            bucket["measured_events"] += 1
        else:
            estimated_events += 1
            bucket["estimated_events"] += 1

        if event.get("unpriced"):
            unpriced_events += 1
            bucket["unpriced_events"] += 1
        elif cost is not None:
            total_cost_usd += float(cost)
            bucket["cost_usd"] += float(cost)

        if event.get("zero_cost_local"):
            zero_cost_events += 1
            bucket["zero_cost_events"] += 1

    for bucket in by_source.values():
        bucket["cost_usd"] = round(bucket["cost_usd"], 10)

    def _share(part: int) -> float:
        return round(part / total_events, 6) if total_events > 0 else 0.0

    sorted_skipped = {k: int(skipped_lines[k]) for k in sorted(skipped_lines)}
    return {
        "by_source": {k: by_source[k] for k in sorted(by_source)},
        "currency": pricing.currency,
        "estimated_events": estimated_events,
        "estimated_share": _share(estimated_events),
        "measured_events": measured_events,
        "measured_share": _share(measured_events),
        "pricing_snapshot_date": pricing.snapshot_date,
        "schema_version": "1.0",
        "skipped_lines": sorted_skipped,
        "total_cost_usd": round(total_cost_usd, 10),
        "total_events": total_events,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "total_skipped_lines": sum(sorted_skipped.values()),
        "total_tokens": total_input_tokens + total_output_tokens,
        "unpriced_events": unpriced_events,
        "zero_cost_events": zero_cost_events,
        "zero_cost_local_share": _share(zero_cost_events),
    }


def harvest_usage(
    paths: HarvestPaths,
    pricing_snapshot: Path | str | Mapping[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Harvest all configured usage sources and return ``(cost_ledger, events)``."""
    pricing = PricingSnapshot.from_input(pricing_snapshot)

    transcript_events, transcript_skipped = _harvest_transcripts(paths.transcripts, pricing)
    peer_events, peer_skipped = _harvest_peer_reviews(paths.peer_review_ledger, pricing)
    openrouter_events, openrouter_skipped = _harvest_openrouter(paths.openrouter_receipts, pricing)
    jev_events, jev_skipped = _harvest_jev(paths.jev_receipts, pricing)
    cap_events, cap_skipped = _harvest_capabilities(paths.capability_ledger, pricing)

    all_events = transcript_events + peer_events + openrouter_events + jev_events + cap_events
    all_events.sort(key=lambda e: (e["source"], e["timestamp"], e["record_id"], e["model"]))

    skipped_lines = {
        SOURCE_ANTIGRAVITY_TRANSCRIPT: transcript_skipped,
        SOURCE_CAPABILITY_LEDGER: cap_skipped,
        SOURCE_JEV_RECEIPTS: jev_skipped,
        SOURCE_OPENROUTER_DEEPSEEK: openrouter_skipped,
        SOURCE_PEER_REVIEW: peer_skipped,
    }
    ledger = build_cost_ledger(all_events, pricing=pricing, skipped_lines=skipped_lines)
    return ledger, all_events


def write_harvest_outputs(
    output_dir: Path | str,
    ledger: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
) -> tuple[Path, Path]:
    """Write deterministic ``COST_LEDGER.json`` and ``COST_EVENTS.jsonl``."""
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    ledger_path = out / "COST_LEDGER.json"
    ledger_path.write_text(
        json.dumps(ledger, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    events_path = out / "COST_EVENTS.jsonl"
    lines = [json.dumps(event, sort_keys=True) for event in events]
    events_path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8")

    return ledger_path, events_path
