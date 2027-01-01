"""Deterministic capability savings attribution ledger.

Pure Python 3.10+ stdlib-only module with zero import-time side effects.
Scans active and rotated ``capability_ledger`` JSONL shards as well as
``exec_receipts`` JSON/JSONL sources to compute per-organ and aggregate
savings attribution.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

LEDGER_FILENAME = "capability_ledger.jsonl"
DEFAULT_TOKENS_SAVED_PER_EFFECTIVE = 250
DEFAULT_LATENCY_SAVED_MS_PER_EFFECTIVE = 120.0
DEFAULT_COST_USD_PER_1K_TOKENS = 0.003

_NESTED_SAVINGS_KEYS = ("detail", "metrics", "savings")
_LEDGER_GLOB_PATTERNS = (
    "capability_ledger.jsonl",
    "capability_ledger.jsonl.*",
    "capability_ledger.*.jsonl",
    "capability_ledger-*.jsonl",
)
_EXEC_RECEIPT_ROOT_PATTERNS = (
    "exec_receipts.jsonl",
    "exec_receipts*.jsonl*",
)


def _dedupe_and_sort(paths: list[Path]) -> list[Path]:
    """Deduplicate candidate files by resolved path and sort deterministically."""
    seen: set[Path] = set()
    unique: list[Path] = []
    for candidate in paths:
        if not candidate.is_file():
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved in seen:
            continue
        seen.add(resolved)
        unique.append(candidate)
    unique.sort(key=lambda p: str(p.resolve()) if p.exists() else str(p))
    return unique


def _relative_label(path: Path, ops_dir: Path) -> str:
    """Return a clean POSIX relative label when possible, else the filename."""
    try:
        return path.resolve().relative_to(ops_dir.resolve()).as_posix()
    except (OSError, ValueError):
        return path.name


def discover_ledger_shards(ops_dir: Path | str) -> list[Path]:
    """Deterministically discover active and rotated capability ledger shards.

    Matches:
    - ``capability_ledger.jsonl``
    - ``capability_ledger.jsonl.<suffix>``
    - ``capability_ledger.*.jsonl``
    - ``capability_ledger-*.jsonl``
    """
    base = Path(ops_dir)
    if not base.is_dir():
        return []
    candidates: list[Path] = []
    for pattern in _LEDGER_GLOB_PATTERNS:
        candidates.extend(base.glob(pattern))
    return _dedupe_and_sort(candidates)


def discover_exec_receipt_sources(ops_dir: Path | str) -> list[Path]:
    """Deterministically discover exec receipt JSON and JSONL sources.

    Matches:
    - ``<ops_dir>/exec_receipts/*.json``
    - ``<ops_dir>/exec_receipts.jsonl``
    - ``<ops_dir>/exec_receipts*.jsonl*``
    """
    base = Path(ops_dir)
    if not base.is_dir():
        return []
    candidates: list[Path] = []
    receipts_dir = base / "exec_receipts"
    if receipts_dir.is_dir():
        candidates.extend(receipts_dir.glob("*.json"))
    for pattern in _EXEC_RECEIPT_ROOT_PATTERNS:
        candidates.extend(base.glob(pattern))
    return _dedupe_and_sort(candidates)


def _to_finite_float(value: Any) -> float | None:
    """Convert numeric values (excluding bool) to a finite float, or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if math.isfinite(num):
            return num
    return None


def _extract_numeric(record: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    """Extract the first finite numeric value for *keys* at top level or nested."""
    for key in keys:
        if key in record:
            parsed = _to_finite_float(record[key])
            if parsed is not None:
                return parsed
    for nested_key in _NESTED_SAVINGS_KEYS:
        nested = record.get(nested_key)
        if isinstance(nested, dict):
            for key in keys:
                if key in nested:
                    parsed = _to_finite_float(nested[key])
                    if parsed is not None:
                        return parsed
    return None


def _extract_organ_id(record: dict[str, Any]) -> str:
    """Resolve an event's organ_id from top level or nested detail/metrics."""
    for key in ("organ_id", "organ", "capability_id"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    detail = record.get("detail")
    if isinstance(detail, dict):
        for key in ("organ_id", "organ", "capability_id"):
            val = detail.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return "unknown"


def _extract_kind(record: dict[str, Any]) -> str | None:
    """Resolve an event's kind from top level or nested detail."""
    val = record.get("kind")
    if isinstance(val, str) and val.strip():
        return val.strip()
    detail = record.get("detail")
    if isinstance(detail, dict):
        nested_val = detail.get("kind")
        if isinstance(nested_val, str) and nested_val.strip():
            return nested_val.strip()
    return None


def _is_effective(record: dict[str, Any]) -> bool:
    """Return True if the record represents an effective capability event."""
    if record.get("effective") is True:
        return True
    if record.get("event_type") == "effective":
        return True
    if record.get("status") == "effective":
        return True
    receipt = record.get("receipt")
    if isinstance(receipt, dict) and receipt.get("ok") is True:
        return True
    return record.get("ok") is True


def _new_bucket() -> dict[str, Any]:
    return {
        "tokens_saved_est": 0,
        "latency_saved_ms": 0.0,
        "cost_usd_saved": 0.0,
        "invoked_count": 0,
        "effective_count": 0,
        "effectiveness_rate": 0.0,
        "explicit_savings_events": 0,
        "fallback_attributed_events": 0,
    }


def _finalize_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    invoked = int(bucket["invoked_count"])
    effective = int(bucket["effective_count"])
    bucket["tokens_saved_est"] = round(bucket["tokens_saved_est"])
    bucket["latency_saved_ms"] = round(float(bucket["latency_saved_ms"]), 3)
    bucket["cost_usd_saved"] = round(float(bucket["cost_usd_saved"]), 6)
    bucket["effectiveness_rate"] = round(effective / invoked, 6) if invoked > 0 else 0.0
    return bucket


def _process_record(
    record: dict[str, Any],
    *,
    organ_filter: str | None,
    kind_filter: str | None,
    default_tokens_per_effective: int,
    default_latency_ms_per_effective: float,
    cost_usd_per_1k_tokens: float,
    totals: dict[str, Any],
    by_organ: dict[str, dict[str, Any]],
) -> None:
    rec_organ = _extract_organ_id(record)
    if organ_filter is not None and rec_organ != organ_filter:
        return
    rec_kind = _extract_kind(record)
    if kind_filter is not None and rec_kind != kind_filter:
        return

    effective = _is_effective(record)
    tokens_raw = _extract_numeric(record, ("tokens_saved_est", "tokens_saved"))
    latency_raw = _extract_numeric(record, ("latency_saved_ms",))
    cost_raw = _extract_numeric(record, ("cost_usd_saved",))

    tokens = max(0.0, tokens_raw) if tokens_raw is not None else 0.0
    latency = max(0.0, latency_raw) if latency_raw is not None else 0.0
    cost = max(0.0, cost_raw) if cost_raw is not None else 0.0

    has_explicit = tokens > 0.0 or latency > 0.0 or cost > 0.0
    used_fallback = False

    if has_explicit:
        if cost <= 0.0 and tokens > 0.0:
            cost = round((tokens / 1000.0) * cost_usd_per_1k_tokens, 6)
    elif effective:
        used_fallback = True
        tokens = float(max(0, default_tokens_per_effective))
        latency = float(max(0.0, default_latency_ms_per_effective))
        cost = round((tokens / 1000.0) * cost_usd_per_1k_tokens, 6)

    bucket = by_organ.get(rec_organ)
    if bucket is None:
        bucket = _new_bucket()
        by_organ[rec_organ] = bucket

    for target in (totals, bucket):
        target["invoked_count"] += 1
        if effective:
            target["effective_count"] += 1
        target["tokens_saved_est"] += tokens
        target["latency_saved_ms"] += latency
        target["cost_usd_saved"] += cost
        if has_explicit:
            target["explicit_savings_events"] += 1
        elif used_fallback:
            target["fallback_attributed_events"] += 1


def _read_jsonl_records(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Read JSON objects from a JSONL file, counting malformed/non-dict lines."""
    records: list[dict[str, Any]] = []
    malformed = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    payload = json.loads(stripped)
                except (json.JSONDecodeError, ValueError):
                    malformed += 1
                    continue
                if isinstance(payload, dict):
                    records.append(payload)
                else:
                    malformed += 1
    except OSError:
        malformed += 1
    return records, malformed


def _read_json_records(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Read JSON object (or list of objects) from a ``.json`` file."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [], 1
    if not text.strip():
        return [], 0
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return [], 1
    if isinstance(payload, dict):
        return [payload], 0
    if isinstance(payload, list):
        records: list[dict[str, Any]] = []
        malformed = 0
        for item in payload:
            if isinstance(item, dict):
                records.append(item)
            else:
                malformed += 1
        return records, malformed
    return [], 1


def compute_capability_savings_attribution(
    ops_dir: Path | str,
    *,
    organ_id: str | None = None,
    kind: str | None = None,
    default_tokens_per_effective: int = DEFAULT_TOKENS_SAVED_PER_EFFECTIVE,
    default_latency_ms_per_effective: float = DEFAULT_LATENCY_SAVED_MS_PER_EFFECTIVE,
    cost_usd_per_1k_tokens: float = DEFAULT_COST_USD_PER_1K_TOKENS,
) -> dict[str, Any]:
    """Compute deterministic capability savings attribution for ``ops_dir``."""
    base = Path(ops_dir)
    ledger_shards = discover_ledger_shards(base)
    exec_sources = discover_exec_receipt_sources(base)

    totals = _new_bucket()
    by_organ: dict[str, dict[str, Any]] = {}
    malformed_lines_skipped = 0

    for shard in ledger_shards:
        records, malformed = _read_jsonl_records(shard)
        malformed_lines_skipped += malformed
        for record in records:
            _process_record(
                record,
                organ_filter=organ_id,
                kind_filter=kind,
                default_tokens_per_effective=default_tokens_per_effective,
                default_latency_ms_per_effective=default_latency_ms_per_effective,
                cost_usd_per_1k_tokens=cost_usd_per_1k_tokens,
                totals=totals,
                by_organ=by_organ,
            )

    for source in exec_sources:
        if source.suffix.lower() == ".json":
            records, malformed = _read_json_records(source)
        else:
            records, malformed = _read_jsonl_records(source)
        malformed_lines_skipped += malformed
        for record in records:
            _process_record(
                record,
                organ_filter=organ_id,
                kind_filter=kind,
                default_tokens_per_effective=default_tokens_per_effective,
                default_latency_ms_per_effective=default_latency_ms_per_effective,
                cost_usd_per_1k_tokens=cost_usd_per_1k_tokens,
                totals=totals,
                by_organ=by_organ,
            )

    _finalize_bucket(totals)
    totals["shards_scanned"] = len(ledger_shards)
    totals["exec_receipt_sources_scanned"] = len(exec_sources)
    totals["malformed_lines_skipped"] = malformed_lines_skipped

    sorted_by_organ = {
        key: _finalize_bucket(by_organ[key]) for key in sorted(by_organ)
    }

    return {
        "schema_version": "1.0",
        "ops_dir": str(base),
        "totals": totals,
        "by_organ": sorted_by_organ,
        "shards_scanned": [_relative_label(p, base) for p in ledger_shards],
        "exec_receipt_sources_scanned": [_relative_label(p, base) for p in exec_sources],
    }


def summarize_capability_savings(
    ops_dir: Path | str,
    *,
    organ_id: str | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    """Return the aggregate ``totals`` dict from capability savings attribution."""
    attribution = compute_capability_savings_attribution(
        ops_dir,
        organ_id=organ_id,
        kind=kind,
    )
    return dict(attribution["totals"])
