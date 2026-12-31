"""Unified S0/S1/S2 cost arbitrage telemetry reader.

Reads real telemetry and receipt logs under ``<repo_root>/.ops/`` across:
- ``smartscripts`` (S0 local deterministic SmartScripts)
- ``blood_s0`` (S0 native Blood invocations)
- ``jev_s1`` (S1 hosted Jev receipts)
- ``openrouter_s2`` (S2 OpenRouter ``:floor`` spend and cache savings)

Honesty invariant: missing directories, missing files, or malformed lines are
skipped safely, and ``observed`` is ``True`` strictly when at least one source
has ``>= 1`` real event within the requested time window. No numbers are ever
fabricated.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .budget.ledger import (
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from .jev_chain_lock import JevChainLock, append_jev_chain_record
from .jev_receipt_lock import compute_receipt_hash
from .jev_response_cache import JevResponseCache, compute_cache_key, get_default_cache

SCHEMA_VERSION = "cost_arbitrage.v1"
VALID_SINCE_WINDOWS: tuple[str, ...] = ("24h", "7d", "all")
SOURCE_KEYS: tuple[str, ...] = ("smartscripts", "jev_s1", "openrouter_s2", "blood_s0")
OPENROUTER_S2_FLOOR_MODEL: str = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"

_EMBEDDED_LLM_SCOPES: frozenset[str] = frozenset({
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    DEFAULT_DOGFOOD_EMBEDDED_LLM_SCOPE,
})

_WINDOW_DELTAS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
}

_TIMESTAMP_KEYS: tuple[str, ...] = (
    "ts_utc",
    "timestamp_utc",
    "timestamp",
    "ts",
    "committed_at",
    "completed_utc",
    "completed_at",
    "created_at",
    "generated_at",
    "time_utc",
)

_COST_KEYS: tuple[str, ...] = (
    "cost_usd_est",
    "realized_spend_usd",
    "cost_usd",
    "actual_usd",
    "spend_usd",
)

_SAVINGS_KEYS: tuple[str, ...] = (
    "cache_savings_usd",
    "cache_saved_usd",
    "savings_usd",
    "saved_usd",
)

_INVOKED_STATES = frozenset({"invoked", "started", "start", "pending"})
_GENESIS_PREV_SHA256 = "0" * 64
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

# Conservative per-call frontier baseline estimates (USD/call) for
# deterministic offload savings delta calculation.
_FRONTIER_BASELINE_PER_CALL_USD: dict[str, float] = {
    "s0": 0.015,
    "s1": 0.012,
    "s2": 0.008,
}


def _resolve_ops_dir(root: Path) -> Path:
    """Prefer ``<root>/.ops`` if present so isolated fixtures stay local.

    Only fall back to ``config_loader.resolve_ops_root`` for linked git
    worktrees (where ``<root>/.git`` is a file pointing at the primary repo)
    so unrelated parent directories (e.g. ``Temp/.ops``) never leak into
    empty-repo callers or tests.
    """
    local_ops = root / ".ops"
    if local_ops.is_dir():
        return local_ops
    if (root / ".git").is_file():
        try:
            from fractalpus.config_loader import resolve_ops_root

            resolved = resolve_ops_root(root)
            if isinstance(resolved, Path) and resolved.is_dir():
                return resolved
        except (ImportError, OSError, RuntimeError, ValueError):
            return local_ops
    return local_ops


def _is_cache_hit(record: Mapping[str, Any]) -> bool:
    """Return True when a Jev S1 or OpenRouter S2 record indicates a cache hit."""
    if record.get("cache_hit") is True:
        return True
    for key in ("cached_tokens", "cache_read_input_tokens"):
        if _safe_nonneg_float(record.get(key)) > 0.0:
            return True
    for nested_key in ("usage", "cost", "billing", "detail", "details", "metadata"):
        nested = record.get(nested_key)
        if isinstance(nested, Mapping):
            if nested.get("cache_hit") is True:
                return True
            for key in ("cached_tokens", "cache_read_input_tokens"):
                if _safe_nonneg_float(nested.get(key)) > 0.0:
                    return True
    return _extract_first_amount(record, _SAVINGS_KEYS) > 0.0


def _empty_jev_chain() -> dict[str, Any]:
    return {
        "observed": False,
        "total_chained": 0,
        "verified_links": 0,
        "broken_links": 0,
        "concurrent_append_forks": 0,
        "tampered_records": 0,
        "orphan_links": 0,
        "diagnosis": "no_chained_receipts",
        "valid": False,
        "head_sha256": "",
    }


def _classify_chain_diagnosis(
    *,
    total_chained: int,
    broken_links: int,
    concurrent_append_forks: int,
    tampered_records: int,
    orphan_links: int,
) -> str:
    if total_chained == 0:
        return "no_chained_receipts"
    if broken_links == 0 and tampered_records == 0:
        return "valid"
    classes = [
        name
        for name, count in (
            ("payload_tamper", tampered_records),
            ("concurrent_append_forks", concurrent_append_forks),
            ("orphan_links", orphan_links),
        )
        if count > 0
    ]
    if len(classes) == 1:
        return classes[0]
    if len(classes) > 1:
        return "mixed_integrity_issues"
    return "broken_links"


def _verify_jev_hash_chain(path: Path) -> dict[str, Any]:
    """Verify ``prev_receipt_sha256`` -> ``receipt_sha256`` links in ``jev_receipts.jsonl``.

    Distinguishes:
      - **concurrent_append_forks**: ``prev_receipt_sha256`` references a previously
        seen valid ``receipt_sha256`` (or genesis) instead of the immediately
        preceding record — typical of pre-lock concurrent writers.
      - **tampered_records**: a 64-hex ``receipt_sha256`` does not match the
        recomputed canonical SHA-256 of the record payload.
      - **orphan_links**: ``prev_receipt_sha256`` references an unknown/missing hash
        not previously seen in the ledger.
    """
    total_chained = 0
    verified_links = 0
    broken_links = 0
    concurrent_append_forks = 0
    tampered_records = 0
    orphan_links = 0
    seen_valid_hashes: set[str] = {_GENESIS_PREV_SHA256}
    prev_expected: str | None = None
    head_sha256 = ""

    for rec in _iter_jsonl_records(path):
        rec_sha = rec.get("receipt_sha256")
        prev_sha = rec.get("prev_receipt_sha256")
        if not (isinstance(rec_sha, str) and rec_sha.strip()):
            continue
        if not (isinstance(prev_sha, str) and prev_sha.strip()):
            continue
        rec_sha = rec_sha.strip()
        prev_sha = prev_sha.strip()
        total_chained += 1

        payload_ok = True
        is_canonical_receipt = bool(
            isinstance(rec.get("schema_version"), str)
            and rec.get("schema_version", "").strip()
            and isinstance(rec.get("call_id"), str)
            and rec.get("call_id", "").strip()
        )
        if is_canonical_receipt and _SHA256_HEX_RE.match(rec_sha):
            try:
                recomputed = compute_receipt_hash(rec)
            except (TypeError, ValueError):
                recomputed = ""
            if recomputed != rec_sha:
                payload_ok = False
                tampered_records += 1

        expected = _GENESIS_PREV_SHA256 if prev_expected is None else prev_expected
        if prev_sha == expected:
            if payload_ok:
                verified_links += 1
            else:
                broken_links += 1
        else:
            broken_links += 1
            if prev_sha in seen_valid_hashes:
                concurrent_append_forks += 1
            else:
                orphan_links += 1

        if payload_ok:
            seen_valid_hashes.add(rec_sha)
        prev_expected = rec_sha
        head_sha256 = rec_sha

    if total_chained == 0:
        return _empty_jev_chain()

    diagnosis = _classify_chain_diagnosis(
        total_chained=total_chained,
        broken_links=broken_links,
        concurrent_append_forks=concurrent_append_forks,
        tampered_records=tampered_records,
        orphan_links=orphan_links,
    )
    return {
        "observed": True,
        "total_chained": total_chained,
        "verified_links": verified_links,
        "broken_links": broken_links,
        "concurrent_append_forks": concurrent_append_forks,
        "tampered_records": tampered_records,
        "orphan_links": orphan_links,
        "diagnosis": diagnosis,
        "valid": broken_links == 0 and tampered_records == 0,
        "head_sha256": head_sha256,
    }


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_cutoff(since: str, ref_now: datetime) -> datetime | None:
    if not isinstance(since, str) or since not in VALID_SINCE_WINDOWS:
        raise ValueError(
            f"Unsupported since window: {since!r}. Expected one of {VALID_SINCE_WINDOWS}."
        )
    if since == "all":
        return None
    return ref_now - _WINDOW_DELTAS[since]


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num <= 0:
            return None
        if num >= 1e12:
            num /= 1000.0
        try:
            return datetime.fromtimestamp(num, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _extract_timestamp(record: Mapping[str, Any]) -> datetime | None:
    for key in _TIMESTAMP_KEYS:
        if key in record:
            ts = _parse_timestamp(record.get(key))
            if ts is not None:
                return ts
    for nested_key in ("meta", "metadata", "detail", "details"):
        nested = record.get(nested_key)
        if isinstance(nested, Mapping):
            for key in _TIMESTAMP_KEYS:
                if key in nested:
                    ts = _parse_timestamp(nested.get(key))
                    if ts is not None:
                        return ts
    return None


def _in_window(record: Mapping[str, Any], cutoff: datetime | None) -> bool:
    if cutoff is None:
        return True
    ts = _extract_timestamp(record)
    if ts is None:
        return False
    return ts >= cutoff


def _require_nonneg_finite_float(value: Any, name: str) -> float:
    """Validate that ``value`` is a finite non-negative int/float (rejecting bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            f"{name} must be a finite non-negative number, got {type(value).__name__}"
        )
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if num < 0.0:
        raise ValueError(f"{name} must be non-negative, got {value!r}")
    return num


def _safe_nonneg_float(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) and num >= 0.0 else 0.0
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return 0.0
        try:
            num = float(cleaned)
        except ValueError:
            return 0.0
        return num if math.isfinite(num) and num >= 0.0 else 0.0
    return 0.0


def _extract_first_amount(record: Mapping[str, Any], keys: tuple[str, ...]) -> float:
    for key in keys:
        if key in record and record.get(key) is not None:
            return _safe_nonneg_float(record.get(key))
    for nested_key in ("usage", "cost", "billing", "detail", "details", "metadata"):
        nested = record.get(nested_key)
        if isinstance(nested, Mapping):
            for key in keys:
                if key in nested and nested.get(key) is not None:
                    return _safe_nonneg_float(nested.get(key))
    return 0.0


def _rel_label(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _iter_jsonl_records(path: Path) -> Iterable[dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


def _iter_json_records(path: Path) -> Iterable[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return
    if not raw:
        return
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return
    if isinstance(obj, dict):
        yield obj
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                yield item


def _iter_records_from_file(path: Path) -> Iterable[dict[str, Any]]:
    if path.suffix.lower() == ".jsonl":
        yield from _iter_jsonl_records(path)
    elif path.suffix.lower() == ".json":
        yield from _iter_json_records(path)


def _discover_files(ops_dir: Path, direct_rels: tuple[str, ...], globs: tuple[str, ...]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for rel in direct_rels:
        candidate = ops_dir / rel
        if candidate.is_file():
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append(candidate)
    for pattern in globs:
        try:
            matches = sorted(ops_dir.glob(pattern))
        except OSError:
            continue
        for candidate in matches:
            if candidate.is_file():
                resolved = candidate.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(candidate)
    return found


def _empty_bucket() -> dict[str, Any]:
    return {
        "observed": False,
        "events": 0,
        "spend_usd": 0.0,
        "cache_savings_usd": 0.0,
        "files_scanned": [],
    }


def _record_event(
    bucket: dict[str, Any],
    record: Mapping[str, Any],
    *,
    cost_keys: tuple[str, ...] = _COST_KEYS,
    savings_keys: tuple[str, ...] = _SAVINGS_KEYS,
) -> None:
    bucket["events"] += 1
    bucket["spend_usd"] += _extract_first_amount(record, cost_keys)
    bucket["cache_savings_usd"] += _extract_first_amount(record, savings_keys)


def _is_paired_invoked_event(record: Mapping[str, Any]) -> bool:
    state = str(record.get("state") or record.get("stage") or "").strip().lower()
    return state in _INVOKED_STATES


def _classify_capability_ledger_row(record: Mapping[str, Any]) -> str | None:
    kind = str(record.get("kind") or "").strip().lower()
    cap_id = str(record.get("capability_id") or "").strip().lower()
    if kind == "native_blood" or cap_id.startswith(("native_blood.", "blood.")):
        return "blood_s0"
    if kind in {"smartscript", "smartscripts"} or cap_id.startswith("smartscript"):
        return "smartscripts"
    return None


def _extract_model_slug(record: Mapping[str, Any]) -> str:
    """Return the normalized model slug from a telemetry record, if present."""
    for key in ("model", "answered_model", "requested_model", "model_id"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("detail", "details", "metadata", "meta"):
        nested = record.get(nested_key)
        if isinstance(nested, Mapping):
            for key in ("model", "answered_model", "requested_model", "model_id"):
                val = nested.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


def _is_s2_floor_model(model: str) -> bool:
    """Return True when ``model`` targets the S2 ``:floor`` tier."""
    cleaned = model.strip().lower()
    if not cleaned:
        return False
    return cleaned == OPENROUTER_S2_FLOOR_MODEL.lower() or cleaned.endswith(":floor")


def _empty_s2_floor() -> dict[str, Any]:
    return {
        "observed": False,
        "model": OPENROUTER_S2_FLOOR_MODEL,
        "events": 0,
        "spend_usd": 0.0,
        "cache_savings_usd": 0.0,
        "cache_hits": 0,
        "source": "none",
    }


def _is_openrouter_row(record: Mapping[str, Any], *, from_openrouter_file: bool) -> bool:
    if from_openrouter_file:
        return True
    provider = str(record.get("provider") or "").strip().lower()
    model = _extract_model_slug(record).lower()
    source = str(record.get("source") or record.get("caller_scope") or "").strip().lower()
    endpoint = str(record.get("endpoint_url") or record.get("endpoint") or "").strip().lower()
    event = str(record.get("event") or "").strip().lower()
    if "openrouter" in provider or "openrouter" in endpoint or "openrouter" in source or "openrouter" in event:
        return True
    has_cost_or_usage = any(
        k in record
        for k in (*_COST_KEYS, *_SAVINGS_KEYS, "cache_hit", "tokens_prompt", "input_tokens", "cached_tokens")
    )
    if _is_s2_floor_model(model) or model.startswith(OPENROUTER_DEEPSEEK_V41_1214_MODEL.lower()):
        return has_cost_or_usage
    return bool(
        model.startswith(("deepseek/", "openai/", "anthropic/", "google/", "meta-llama/", "qwen/"))
        and has_cost_or_usage
    )


def _finalize_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    events = int(bucket["events"])
    return {
        "observed": events > 0,
        "events": events,
        "spend_usd": round(float(bucket["spend_usd"]), 8),
        "cache_savings_usd": round(float(bucket["cache_savings_usd"]), 8),
        "files_scanned": list(bucket["files_scanned"]),
    }


def append_jev_receipt_locked(
    ledger_path: Path | str,
    record: Mapping[str, Any],
    *,
    timeout_s: float = 15.0,
    fsync: bool = True,
) -> dict[str, Any]:
    """Append a hash-chained Jev receipt under an exclusive cross-platform lock."""
    return append_jev_chain_record(
        ledger_path,
        record,
        timeout_s=timeout_s,
        fsync=fsync,
    )


def cached_s1_jev_call(
    payload: Mapping[str, Any] | str,
    fetcher: Callable[[], Any],
    *,
    cache: JevResponseCache | None = None,
    endpoint: str = "",
    model: str = "",
    ttl_seconds: float | None = None,
    estimated_cost_usd: float | None = None,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Execute an S1 Jev call through ``JevResponseCache`` and optionally log a chained receipt."""
    validated_estimated_cost: float | None = (
        _require_nonneg_finite_float(estimated_cost_usd, "estimated_cost_usd")
        if estimated_cost_usd is not None
        else None
    )
    active_cache = cache if cache is not None else get_default_cache()
    result = active_cache.get_or_fetch(
        payload,
        fetcher,
        endpoint=endpoint,
        model=model,
        ttl_seconds=ttl_seconds,
        estimated_cost_usd=validated_estimated_cost,
    )
    if ledger_path is not None:
        receipt: dict[str, Any] = {
            "ts_utc": _format_iso_utc(_utc_now(None)),
            "endpoint": endpoint,
            "model": model,
            "cache_key": result.get("cache_key", compute_cache_key(payload, endpoint=endpoint, model=model)),
            "cache_hit": bool(result.get("cache_hit", False)),
            "cache_savings_usd": _safe_nonneg_float(result.get("cache_savings_usd", 0.0)),
            "cached_tokens": int(_safe_nonneg_float(result.get("cached_tokens", 0))),
        }
        if validated_estimated_cost is not None and not receipt["cache_hit"]:
            receipt["cost_usd_est"] = validated_estimated_cost
        chained = append_jev_chain_record(ledger_path, receipt)
        result["receipt"] = chained
    return result


def _empty_s2b_reservations() -> dict[str, Any]:
    return {
        "total": 0,
        "reserved": 0,
        "committed": 0,
        "expired": 0,
        "bus_expired": 0,
        "committed_usd": 0.0,
        "estimated_usd": 0.0,
    }


def _reconcile_reservation_records(
    records: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fold reservation records by ID, ensuring ``COMMITTED`` reconciles prior expiry leaks."""
    ref_now = _utc_now(now)
    by_id: dict[str, dict[str, Any]] = {}
    anon_seq = 0

    for raw in records:
        if not isinstance(raw, Mapping):
            continue
        rec = dict(raw)
        rid_raw = rec.get("reservation_id") or rec.get("id")
        if rid_raw is None or not str(rid_raw).strip():
            anon_seq += 1
            rid = f"__anon_{anon_seq}"
        else:
            rid = str(rid_raw).strip()

        status = str(rec.get("status") or rec.get("state") or "").strip().lower()
        prev = by_id.get(rid)
        if prev is not None:
            prev_status = str(prev.get("status") or prev.get("state") or "").strip().lower()
            # Keep COMMITTED sticky against stale/out-of-order EXPIRED or RESERVED rows.
            if prev_status == "committed" and status != "committed":
                continue
            merged = dict(prev)
            merged.update(rec)
            by_id[rid] = merged
        else:
            by_id[rid] = rec

    summary = _empty_s2b_reservations()
    committed_rows: list[dict[str, Any]] = []
    for rec in by_id.values():
        summary["total"] += 1
        status = str(rec.get("status") or rec.get("state") or "reserved").strip().lower()
        est_usd = _safe_nonneg_float(rec.get("estimated_usd") or rec.get("reserved_usd"))
        summary["estimated_usd"] += est_usd

        if status == "committed":
            actual_usd = _extract_first_amount(rec, ("actual_usd", "committed_usd", *_COST_KEYS))
            summary["committed"] += 1
            summary["committed_usd"] += actual_usd
            committed_rows.append(rec)
        elif status == "bus_expired":
            summary["bus_expired"] += 1
            summary["expired"] += 1
        elif status == "expired":
            summary["expired"] += 1
        else:
            expires_at = _parse_timestamp(rec.get("expires_at"))
            if expires_at is not None and ref_now >= expires_at:
                summary["expired"] += 1
            else:
                summary["reserved"] += 1

    summary["committed_usd"] = round(float(summary["committed_usd"]), 8)
    summary["estimated_usd"] = round(float(summary["estimated_usd"]), 8)
    return summary, committed_rows


class S2BSwarmReservationLedger:
    """Thread-safe JSONL-backed budget reservation ledger for ``s2b_swarm``."""

    def __init__(self, ledger_path: Path | str) -> None:
        self.path = Path(ledger_path)
        self._lock = threading.RLock()

    def _append(self, record: Mapping[str, Any]) -> dict[str, Any]:
        entry = dict(record)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n"
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
        return entry

    def reserve(
        self,
        reservation_id: str,
        *,
        estimated_usd: float,
        scope: str = "s2b_swarm",
        ttl_seconds: float = 300.0,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        rid = str(reservation_id).strip()
        if not rid:
            raise ValueError("reservation_id must be non-empty")
        validated_estimated = _require_nonneg_finite_float(estimated_usd, "estimated_usd")
        validated_ttl = _require_nonneg_finite_float(ttl_seconds, "ttl_seconds")
        ref_now = _utc_now(now)
        expires_at = ref_now + timedelta(seconds=validated_ttl)
        record: dict[str, Any] = {
            "reservation_id": rid,
            "scope": scope,
            "status": "RESERVED",
            "estimated_usd": validated_estimated,
            "ts_utc": _format_iso_utc(ref_now),
            "expires_at": _format_iso_utc(expires_at),
        }
        with self._lock:
            return self._append(record)

    def commit(
        self,
        reservation_id: str,
        *,
        actual_usd: float,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        rid = str(reservation_id).strip()
        if not rid:
            raise ValueError("reservation_id must be non-empty")
        validated_actual = _require_nonneg_finite_float(actual_usd, "actual_usd")
        ref_now = _utc_now(now)
        record: dict[str, Any] = {
            "reservation_id": rid,
            "status": "COMMITTED",
            "actual_usd": validated_actual,
            "ts_utc": _format_iso_utc(ref_now),
        }
        with self._lock:
            return self._append(record)

    def reconcile(self, now: datetime | None = None) -> dict[str, Any]:
        with self._lock:
            records = list(_iter_jsonl_records(self.path)) if self.path.is_file() else []
        summary, _ = _reconcile_reservation_records(records, now=now)
        return summary


def _read_s2b_sqlite_reservations(db_path: Path) -> list[dict[str, Any]]:
    """Read rows from a ``reservations`` table in an SQLite ledger, if present."""
    if not db_path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='reservations'"
            )
            if cur.fetchone() is None:
                return []
            for row in conn.execute("SELECT * FROM reservations"):
                rows.append(dict(row))
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return []
    return rows


def collect_cost_arbitrage(
    repo_root: Path | str | None = None,
    *,
    since: str = "all",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Collect real S0/S1/S2 cost arbitrage telemetry under ``<repo_root>/.ops/``."""
    ref_now = _utc_now(now)
    cutoff = _parse_cutoff(since, ref_now)
    root = Path(repo_root).expanduser().resolve() if repo_root is not None else Path.cwd().resolve()
    ops_dir = _resolve_ops_dir(root)

    all_source_keys = (*SOURCE_KEYS, "s2b_swarm")
    buckets: dict[str, dict[str, Any]] = {key: _empty_bucket() for key in all_source_keys}
    scanned_sets: dict[str, set[str]] = {key: set() for key in all_source_keys}
    jev_chain = _empty_jev_chain()
    s2_floor = _empty_s2_floor()
    s1_s2_cache_hits = 0
    cache_stats_hits = 0
    cache_stats_total = 0
    s2b_reservation_records: list[dict[str, Any]] = []
    embedded_s2_sqlite_rows: list[tuple[Path, dict[str, Any]]] = []

    def _mark_scanned(source_key: str, path: Path) -> None:
        label = _rel_label(path, root)
        if label not in scanned_sets[source_key]:
            scanned_sets[source_key].add(label)
            buckets[source_key]["files_scanned"].append(label)

    if ops_dir.is_dir():
        # Verify Jev receipt hash chain across the full ledger before window filtering.
        jev_ledger = ops_dir / "jev_receipts.jsonl"
        if jev_ledger.is_file():
            jev_chain = _verify_jev_hash_chain(jev_ledger)

        # Optional Jev cache stats file.
        cache_stats_path = ops_dir / "jev_cache_stats.json"
        if cache_stats_path.is_file():
            for stats_rec in _iter_json_records(cache_stats_path):
                hits = int(_safe_nonneg_float(stats_rec.get("hits")))
                misses = int(_safe_nonneg_float(stats_rec.get("misses")))
                total = int(_safe_nonneg_float(stats_rec.get("total_requests"))) or (hits + misses)
                cache_stats_hits += hits
                cache_stats_total += total
                savings = _safe_nonneg_float(stats_rec.get("cache_savings_usd"))
                if savings > 0.0:
                    buckets["jev_s1"]["cache_savings_usd"] += savings
                    _mark_scanned("jev_s1", cache_stats_path)

        # 1. Hosted Jev S1 receipts
        jev_files = _discover_files(
            ops_dir,
            direct_rels=("jev_receipts.jsonl",),
            globs=("jev/*.jsonl", "jev/*.json", "telemetry/jev*.jsonl", "telemetry/jev*.json"),
        )
        for path in jev_files:
            _mark_scanned("jev_s1", path)
            for rec in _iter_records_from_file(path):
                if not _in_window(rec, cutoff):
                    continue
                _record_event(buckets["jev_s1"], rec)
                if _is_cache_hit(rec):
                    s1_s2_cache_hits += 1

        # 2. Shared capability ledger (Blood S0 & SmartScripts S0)
        cap_ledger = ops_dir / "capability_ledger.jsonl"
        if cap_ledger.is_file():
            for rec in _iter_jsonl_records(cap_ledger):
                target = _classify_capability_ledger_row(rec)
                if target is None:
                    continue
                _mark_scanned(target, cap_ledger)
                if _is_paired_invoked_event(rec):
                    continue
                if not _in_window(rec, cutoff):
                    continue
                _record_event(buckets[target], rec)

        # 3. SmartScripts dedicated logs / receipts
        ss_files = _discover_files(
            ops_dir,
            direct_rels=(
                "smartscripts/exec_receipts.jsonl",
                "smartscripts/trajectories.wal.jsonl",
                "trajectories.wal.jsonl",
            ),
            globs=(
                "smartscripts/receipts/*.json",
                "smartscripts/receipts/*.jsonl",
                "smartscripts/history/*.json",
                "smartscripts/history/*.jsonl",
                "telemetry/smartscripts*.jsonl",
                "telemetry/smartscripts*.json",
            ),
        )
        for path in ss_files:
            _mark_scanned("smartscripts", path)
            for rec in _iter_records_from_file(path):
                if not _in_window(rec, cutoff):
                    continue
                _record_event(buckets["smartscripts"], rec)

        # 4. Blood S0 dedicated logs / receipts
        blood_files = _discover_files(
            ops_dir,
            direct_rels=(),
            globs=(
                "blood/*.jsonl",
                "blood/*.json",
                "telemetry/blood*.jsonl",
                "telemetry/blood*.json",
            ),
        )
        for path in blood_files:
            _mark_scanned("blood_s0", path)
            for rec in _iter_records_from_file(path):
                if not _in_window(rec, cutoff):
                    continue
                _record_event(buckets["blood_s0"], rec)

        # 5. OpenRouter S2 dedicated logs / receipts
        openrouter_files = _discover_files(
            ops_dir,
            direct_rels=(
                "openrouter_receipts.jsonl",
                "embedded_llm_receipts.jsonl",
            ),
            globs=(
                "openrouter/*.jsonl",
                "openrouter/*.json",
                "openrouter*.jsonl",
                "embedded_llm*.jsonl",
                "embedded_llm*.json",
                "telemetry/openrouter*.jsonl",
                "telemetry/openrouter*.json",
                "telemetry/embedded_llm*.jsonl",
                "telemetry/embedded_llm*.json",
            ),
        )
        for path in openrouter_files:
            _mark_scanned("openrouter_s2", path)
            for rec in _iter_records_from_file(path):
                if not _in_window(rec, cutoff):
                    continue
                if _is_openrouter_row(rec, from_openrouter_file=True):
                    _record_event(buckets["openrouter_s2"], rec)
                    hit = _is_cache_hit(rec)
                    if hit:
                        s1_s2_cache_hits += 1
                    if _is_s2_floor_model(_extract_model_slug(rec)):
                        s2_floor["events"] += 1
                        s2_floor["spend_usd"] += _extract_first_amount(rec, _COST_KEYS)
                        s2_floor["cache_savings_usd"] += _extract_first_amount(rec, _SAVINGS_KEYS)
                        if hit:
                            s2_floor["cache_hits"] += 1
                        s2_floor["source"] = "jsonl"

        # 6. Check routing_ledger.jsonl strictly for actual OpenRouter S2 cost/cache rows
        routing_ledger = ops_dir / "routing_ledger.jsonl"
        if routing_ledger.is_file():
            for rec in _iter_jsonl_records(routing_ledger):
                if not _is_openrouter_row(rec, from_openrouter_file=False):
                    continue
                _mark_scanned("openrouter_s2", routing_ledger)
                if not _in_window(rec, cutoff):
                    continue
                _record_event(buckets["openrouter_s2"], rec)
                hit = _is_cache_hit(rec)
                if hit:
                    s1_s2_cache_hits += 1
                if _is_s2_floor_model(_extract_model_slug(rec)):
                    s2_floor["events"] += 1
                    s2_floor["spend_usd"] += _extract_first_amount(rec, _COST_KEYS)
                    s2_floor["cache_savings_usd"] += _extract_first_amount(rec, _SAVINGS_KEYS)
                    if hit:
                        s2_floor["cache_hits"] += 1
                    s2_floor["source"] = "jsonl"

        # 7. s2b_swarm JSONL & SQLite reservation ledgers (plus embedded S2 SQLite fallback)
        s2b_files = _discover_files(
            ops_dir,
            direct_rels=("s2b_swarm_reservations.jsonl",),
            globs=("telemetry/s2b_swarm*.jsonl",),
        )
        for path in s2b_files:
            _mark_scanned("s2b_swarm", path)
            for rec in _iter_jsonl_records(path):
                if not _in_window(rec, cutoff):
                    continue
                s2b_reservation_records.append(rec)

        for db_name in ("budget_ledger.db", "s2b_swarm_budget.db"):
            db_path = ops_dir / db_name
            if db_path.is_file():
                sqlite_rows = _read_s2b_sqlite_reservations(db_path)
                if sqlite_rows:
                    has_s2b_rows = False
                    for rec in sqlite_rows:
                        scope_key = str(rec.get("scope_key") or rec.get("scope") or "").strip().lower()
                        if scope_key in _EMBEDDED_LLM_SCOPES:
                            embedded_s2_sqlite_rows.append((db_path, rec))
                            continue
                        has_s2b_rows = True
                        if not _in_window(rec, cutoff):
                            continue
                        s2b_reservation_records.append(rec)
                    if has_s2b_rows:
                        _mark_scanned("s2b_swarm", db_path)

        # Fallback: surface committed daily_embedded_llm SQLite rows only when no
        # OpenRouter S2 JSONL/routing_ledger events were observed (prevents double-counting).
        if buckets["openrouter_s2"]["events"] == 0 and embedded_s2_sqlite_rows:
            for db_path, rec in embedded_s2_sqlite_rows:
                state = str(rec.get("state") or rec.get("status") or "").strip().lower()
                if state != "committed":
                    continue
                if not _in_window(rec, cutoff):
                    continue
                _mark_scanned("openrouter_s2", db_path)
                _record_event(
                    buckets["openrouter_s2"],
                    rec,
                    cost_keys=("actual_usd", "committed_usd", *_COST_KEYS),
                )
                hit = _is_cache_hit(rec)
                if hit:
                    s1_s2_cache_hits += 1
                s2_floor["events"] += 1
                s2_floor["spend_usd"] += _extract_first_amount(
                    rec, ("actual_usd", "committed_usd", *_COST_KEYS)
                )
                s2_floor["cache_savings_usd"] += _extract_first_amount(rec, _SAVINGS_KEYS)
                if hit:
                    s2_floor["cache_hits"] += 1
                s2_floor["source"] = "sqlite_fallback"

    s2b_reservations, committed_s2b_rows = _reconcile_reservation_records(
        s2b_reservation_records,
        now=ref_now,
    )
    for rec in committed_s2b_rows:
        _record_event(
            buckets["s2b_swarm"],
            rec,
            cost_keys=("actual_usd", "committed_usd", *_COST_KEYS),
        )

    sources = {key: _finalize_bucket(buckets[key]) for key in all_source_keys}
    s0_events = int(sources["smartscripts"]["events"] + sources["blood_s0"]["events"])
    s1_events = int(sources["jev_s1"]["events"])
    s2_events = int(sources["openrouter_s2"]["events"] + sources["s2b_swarm"]["events"])
    jev_calls = s1_events
    s0_blood_zero_cost_calls = int(sources["blood_s0"]["events"])
    total_events = s0_events + s1_events + s2_events
    realized_spend_usd = _safe_nonneg_float(
        round(sum(_safe_nonneg_float(src["spend_usd"]) for src in sources.values()), 8)
    )
    cache_savings_usd = _safe_nonneg_float(
        round(sum(_safe_nonneg_float(src["cache_savings_usd"]) for src in sources.values()), 8)
    )
    observed = total_events > 0

    if observed:
        s0_ratio = _safe_nonneg_float(round(s0_events / total_events, 6))
        s1_ratio = _safe_nonneg_float(round(s1_events / total_events, 6))
        s2_ratio = _safe_nonneg_float(round(s2_events / total_events, 6))
        baseline_usd = _safe_nonneg_float(
            s0_events * _FRONTIER_BASELINE_PER_CALL_USD["s0"]
            + s1_events * _FRONTIER_BASELINE_PER_CALL_USD["s1"]
            + s2_events * _FRONTIER_BASELINE_PER_CALL_USD["s2"]
        )
        offload_delta_usd = max(0.0, baseline_usd - realized_spend_usd)
        usd_saved = _safe_nonneg_float(
            round(max(cache_savings_usd, cache_savings_usd + offload_delta_usd), 6)
        )
    else:
        s0_ratio = 0.0
        s1_ratio = 0.0
        s2_ratio = 0.0
        usd_saved = 0.0

    s1_s2_events = s1_events + s2_events
    total_cache_hits = s1_s2_cache_hits + cache_stats_hits
    total_cache_denom = s1_s2_events + cache_stats_total
    cache_hit_rate = (
        _safe_nonneg_float(round(min(1.0, total_cache_hits / total_cache_denom), 6))
        if total_cache_denom > 0
        else 0.0
    )

    s2_floor_final = {
        "observed": int(s2_floor["events"]) > 0,
        "model": OPENROUTER_S2_FLOOR_MODEL,
        "events": int(s2_floor["events"]),
        "spend_usd": _safe_nonneg_float(round(_safe_nonneg_float(s2_floor["spend_usd"]), 8)),
        "cache_savings_usd": _safe_nonneg_float(
            round(_safe_nonneg_float(s2_floor["cache_savings_usd"]), 8)
        ),
        "cache_hits": int(s2_floor["cache_hits"]),
        "source": str(s2_floor["source"]) if int(s2_floor["events"]) > 0 else "none",
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "since": since,
        "generated_at": _format_iso_utc(ref_now),
        "observed": observed,
        "usd_saved": usd_saved,
        "cache_hit_rate": cache_hit_rate,
        "jev_calls": jev_calls,
        "s0_blood_zero_cost_calls": s0_blood_zero_cost_calls,
        "jev_chain": jev_chain,
        "s2_floor": s2_floor_final,
        "s2b_swarm_reservations": s2b_reservations,
        "totals": {
            "realized_spend_usd": realized_spend_usd,
            "cache_savings_usd": cache_savings_usd,
            "usd_saved": usd_saved,
            "cache_hit_rate": cache_hit_rate,
            "jev_calls": jev_calls,
            "s0_blood_zero_cost_calls": s0_blood_zero_cost_calls,
            "total_events": total_events,
            "s0_events": s0_events,
            "s1_events": s1_events,
            "s2_events": s2_events,
            "s0_offload_ratio": s0_ratio,
            "s1_offload_ratio": s1_ratio,
            "s2_offload_ratio": s2_ratio,
        },
        "sources": sources,
    }


def format_cost_summary(report: dict[str, Any]) -> str:
    """Format a ``cost_arbitrage.v1`` report as a concise human-readable summary."""
    since = report.get("since", "all")
    observed = bool(report.get("observed", False))
    totals = report.get("totals") or {}
    sources = report.get("sources") or {}
    jev_chain = report.get("jev_chain") or {}

    lines = [
        f"Fractalpus Cost Arbitrage (window: {since}, observed: {'yes' if observed else 'no'})",
        f"Generated: {report.get('generated_at', '')}",
    ]

    if not observed:
        lines.append("No telemetry events observed in this window (no fabricated figures).")
    else:
        total_events = int(totals.get("total_events", 0))
        spend = _safe_nonneg_float(totals.get("realized_spend_usd", 0.0))
        savings = _safe_nonneg_float(totals.get("cache_savings_usd", 0.0))
        usd_saved = _safe_nonneg_float(totals.get("usd_saved", report.get("usd_saved", 0.0)))
        cache_hit_rate = _safe_nonneg_float(
            totals.get("cache_hit_rate", report.get("cache_hit_rate", 0.0))
        )
        jev_calls = int(totals.get("jev_calls", report.get("jev_calls", 0)))
        blood_calls = int(
            totals.get(
                "s0_blood_zero_cost_calls", report.get("s0_blood_zero_cost_calls", 0)
            )
        )
        s0_pct = _safe_nonneg_float(totals.get("s0_offload_ratio", 0.0)) * 100.0
        s1_pct = _safe_nonneg_float(totals.get("s1_offload_ratio", 0.0)) * 100.0
        s2_pct = _safe_nonneg_float(totals.get("s2_offload_ratio", 0.0)) * 100.0
        lines.append(
            f"Totals: events={total_events} | spend=${spend:.6f} | "
            f"cache_savings=${savings:.6f} | usd_saved=${usd_saved:.6f} | "
            f"cache_hit_rate={cache_hit_rate * 100.0:.1f}%"
        )
        lines.append(
            f"Tier split: S0={int(totals.get('s0_events', 0))} ({s0_pct:.1f}%) | "
            f"S1={int(totals.get('s1_events', 0))} ({s1_pct:.1f}%) | "
            f"S2={int(totals.get('s2_events', 0))} ({s2_pct:.1f}%)"
        )
        if jev_chain.get("observed"):
            diag = jev_chain.get("diagnosis", "unknown")
            chain_status = (
                f"valid={jev_chain.get('valid', False)} "
                f"({int(jev_chain.get('verified_links', 0))}/{int(jev_chain.get('total_chained', 0))} verified, "
                f"{int(jev_chain.get('broken_links', 0))} broken, "
                f"forks={int(jev_chain.get('concurrent_append_forks', 0))}, "
                f"tampered={int(jev_chain.get('tampered_records', 0))}, "
                f"orphans={int(jev_chain.get('orphan_links', 0))}, "
                f"diagnosis={diag})"
            )
        else:
            chain_status = "unobserved"
        lines.append(
            f"Calls: jev_calls={jev_calls} | s0_blood_zero_cost_calls={blood_calls} | "
            f"jev_chain={chain_status}"
        )

    lines.append("Sources:")
    source_keys_to_show = (*SOURCE_KEYS, "s2b_swarm") if "s2b_swarm" in sources else SOURCE_KEYS
    for key in source_keys_to_show:
        src = sources.get(key) or {}
        src_obs = "yes" if src.get("observed") else "no"
        src_events = int(src.get("events", 0))
        src_spend = _safe_nonneg_float(src.get("spend_usd", 0.0))
        src_savings = _safe_nonneg_float(src.get("cache_savings_usd", 0.0))
        files = src.get("files_scanned") or []
        lines.append(
            f"  - {key:<13} observed={src_obs:<3} events={src_events:<6} "
            f"spend=${src_spend:.6f} savings=${src_savings:.6f} files={len(files)}"
        )

    s2_floor_info = report.get("s2_floor") or {}
    if s2_floor_info.get("observed"):
        lines.append(
            f"S2 :floor ({s2_floor_info.get('model', OPENROUTER_S2_FLOOR_MODEL)}): "
            f"events={int(s2_floor_info.get('events', 0))} "
            f"spend=${_safe_nonneg_float(s2_floor_info.get('spend_usd', 0.0)):.6f} "
            f"cache_savings=${_safe_nonneg_float(s2_floor_info.get('cache_savings_usd', 0.0)):.6f} "
            f"cache_hits={int(s2_floor_info.get('cache_hits', 0))} "
            f"source={s2_floor_info.get('source', 'unknown')}"
        )

    s2b_res = report.get("s2b_swarm_reservations") or {}
    if int(s2b_res.get("total", 0)) > 0:
        lines.append(
            "s2b_swarm reservations: "
            f"total={int(s2b_res.get('total', 0))} "
            f"committed={int(s2b_res.get('committed', 0))} "
            f"reserved={int(s2b_res.get('reserved', 0))} "
            f"expired={int(s2b_res.get('expired', 0))} "
            f"bus_expired={int(s2b_res.get('bus_expired', 0))} "
            f"committed_usd=${_safe_nonneg_float(s2b_res.get('committed_usd', 0.0)):.6f}"
        )

    return "\n".join(lines)


__all__ = [
    "OPENROUTER_S2_FLOOR_MODEL",
    "SCHEMA_VERSION",
    "SOURCE_KEYS",
    "VALID_SINCE_WINDOWS",
    "JevChainLock",
    "JevResponseCache",
    "S2BSwarmReservationLedger",
    "append_jev_receipt_locked",
    "cached_s1_jev_call",
    "collect_cost_arbitrage",
    "compute_cache_key",
    "format_cost_summary",
    "get_default_cache",
]
