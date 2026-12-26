"""Cognitive profiler: trace ledger, spend budget gate, and tier recommendations.

Provides append-only JSONL recording of cognitive execution traces, exact
integer microdollar spend gating, and per-signature summary analytics for
Tier 2 promotion and demotion decisions. Uses only the Python standard library.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

SCHEMA_VERSION = "1.0"
VALID_TIERS = ("T1", "T2", "T3", "T4")
VALID_GUARD_RESULTS = ("pass", "bailout", "not_applicable")
VALID_ATTRIBUTION_DIMENSIONS = ("overlay", "topology", "reflex", "role")
VALID_CAUSAL_DIRECTIONS = ("win_driver", "regression_driver", "neutral")
DEFAULT_LEDGER_RELPATH = Path(".ops") / "cognitive_traces.jsonl"

_HOOK_PASS_STATUSES = frozenset({"ok", "pass", "passed", "success", "succeeded"})
_HOOK_BAILOUT_STATUSES = frozenset({"bailout", "error", "fail", "failed"})
_OPTIONAL_ATTRIBUTION_STR_FIELDS = ("role_id", "topology", "reflex_id", "wave_id")
_FACTOR_KIND_TO_DIMENSION = {
    "specialization_overlay": "overlay",
    "overlay": "overlay",
    "decomposition_topology": "topology",
    "topology": "topology",
    "tool_reflex": "reflex",
    "reflex": "reflex",
    "role": "role",
    "model_tier": "role",
}
_SIGNAL_PRIORITY = {
    "revert_overlay": 0,
    "quarantine_reflex": 0,
    "promote_overlay": 1,
    "tune_topology": 1,
    "hold_inconclusive": 2,
}

PROMOTION_MIN_COUNT = 5
PROMOTION_MIN_PASS_RATE = 0.95
PROMOTION_MAX_RESIDUAL_SLOTS = 1
PROMOTION_MAX_BRANCH_VARIANTS = 4
DEMOTION_WINDOW_SIZE = 20
DEMOTION_MAX_BAILOUT_RATE = 0.15


def canonical_json(payload: Any) -> str:
    """Serialize *payload* to deterministic, compact, ASCII-safe JSON."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _canonical_type_encode(value: Any) -> Any:
    """Recursively tag Python values so distinct types never collide in digests."""
    if value is None:
        return ["N"]
    if isinstance(value, bool):
        return ["B", value]
    if isinstance(value, int):
        return ["I", value]
    if isinstance(value, float):
        if math.isnan(value):
            return ["F", "nan"]
        if math.isinf(value):
            return ["F", "inf" if value > 0 else "-inf"]
        return ["F", value.hex()]
    if isinstance(value, str):
        return ["S", value]
    if isinstance(value, bytes):
        return ["Y", value.hex()]
    if isinstance(value, list):
        return ["L", [_canonical_type_encode(v) for v in value]]
    if isinstance(value, tuple):
        return ["T", [_canonical_type_encode(v) for v in value]]
    if isinstance(value, (set, frozenset)):
        tag = "SET" if isinstance(value, set) else "FSET"
        encoded_items = []
        for v in value:
            ev = _canonical_type_encode(v)
            encoded_items.append([canonical_json(ev), ev])
        encoded_items.sort(key=lambda item: item[0])
        return [tag, encoded_items]
    if isinstance(value, dict):
        encoded_pairs = []
        for k, v in value.items():
            ek = _canonical_type_encode(k)
            encoded_pairs.append([canonical_json(ek), ek, _canonical_type_encode(v)])
        encoded_pairs.sort(key=lambda item: item[0])
        return ["D", encoded_pairs]
    return value


def canonical_digest(payload: Any) -> str:
    """Return lowercase SHA-256 hex digest of type-tagged canonical JSON."""
    encoded = canonical_json(_canonical_type_encode(payload))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def safe_exc_str(exc: BaseException) -> str:
    """Format *exc* without allowing broken __str__/__repr__ to escape."""
    exc_type = type(exc).__name__
    try:
        return f"{exc_type}: {exc}"
    except Exception:  # noqa: BLE001
        pass
    try:
        return f"{exc_type}: {repr(exc)}"
    except Exception:  # noqa: BLE001
        return exc_type


def utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string ending in 'Z'."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_str_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list or tuple of strings")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError(f"{name} entries must be strings")
        result.append(item)
    return result


def _require_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a non-bool int")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _require_non_negative_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite non-negative number")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be finite and non-negative")
    return result


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _safe_non_neg_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        return default
    return result


def _safe_optional_duration_ms(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        return None
    return result


def _first_non_empty_str(*candidates: Any) -> str:
    for value in candidates:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                return stripped
    return ""


def _extract_clean_str_tuple(value: Any, *, drop_none: bool = True) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or (drop_none and stripped == "none"):
            return ()
        return (stripped,)
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            if isinstance(item, str):
                stripped = item.strip()
                if stripped and not (drop_none and stripped == "none"):
                    out.append(stripped)
        return tuple(out)
    return ()


def _to_non_negative_microdollars(value: int | Decimal, name: str) -> int:
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError(f"{name} must be int or Decimal, not {type(value).__name__}")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"{name} must be non-negative")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{name} must be a finite Decimal")
        if value < 0:
            raise ValueError(f"{name} must be non-negative")
        return int(value.to_integral_value(rounding=ROUND_CEILING))
    raise TypeError(f"{name} must be int or Decimal, not {type(value).__name__}")


@dataclass
class BindingClassification:
    """Categorizes bindings discovered while profiling a cognitive trace."""

    constants: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    transforms: list[str] = field(default_factory=list)
    residual_llm_slots: int = 0

    def __post_init__(self) -> None:
        self.constants = _require_str_list(self.constants, "constants")
        self.inputs = _require_str_list(self.inputs, "inputs")
        self.transforms = _require_str_list(self.transforms, "transforms")
        self.residual_llm_slots = _require_non_negative_int(
            self.residual_llm_slots, "residual_llm_slots"
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serializable dictionary."""
        return {
            "constants": list(self.constants),
            "inputs": list(self.inputs),
            "transforms": list(self.transforms),
            "residual_llm_slots": self.residual_llm_slots,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BindingClassification:
        """Construct a validated BindingClassification from a mapping."""
        if not isinstance(data, Mapping):
            raise ValueError("binding_classification must be a mapping")
        return cls(
            constants=data.get("constants", []),
            inputs=data.get("inputs", []),
            transforms=data.get("transforms", []),
            residual_llm_slots=data.get("residual_llm_slots", 0),
        )


@dataclass(frozen=True)
class CognitiveTraceRecord:
    """Immutable record of a single cognitive execution trace."""

    trace_signature_hash: str
    tier: str
    perception_input_hash: str
    perception_diff_bytes: int
    read_set_keys: tuple[str, ...]
    binding_classification: BindingClassification
    guard_result: str
    bailout_reason: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    wall_clock_ms: float = 0.0
    outcome_verified: bool = False
    timestamp_utc: str = field(default_factory=utc_now_iso)
    schema_version: str = SCHEMA_VERSION
    mast_tags: tuple[str, ...] = ()
    role_id: str = ""
    overlay_ids: tuple[str, ...] = ()
    topology: str = ""
    reflex_id: str = ""
    wave_id: str = ""

    def __post_init__(self) -> None:
        _require_non_empty_str(self.trace_signature_hash, "trace_signature_hash")
        if self.tier not in VALID_TIERS:
            raise ValueError(f"tier must be one of {VALID_TIERS}, got {self.tier!r}")
        _require_non_empty_str(self.perception_input_hash, "perception_input_hash")
        _require_non_negative_int(self.perception_diff_bytes, "perception_diff_bytes")
        keys_tuple = tuple(_require_str_list(self.read_set_keys, "read_set_keys"))
        object.__setattr__(self, "read_set_keys", keys_tuple)
        if not isinstance(self.binding_classification, BindingClassification):
            raise TypeError(
                "binding_classification must be a BindingClassification instance"
            )
        if self.guard_result not in VALID_GUARD_RESULTS:
            raise ValueError(
                f"guard_result must be one of {VALID_GUARD_RESULTS}, got {self.guard_result!r}"
            )
        if self.bailout_reason is not None and not isinstance(self.bailout_reason, str):
            raise TypeError("bailout_reason must be a string or None")
        _require_non_negative_int(self.tokens_in, "tokens_in")
        _require_non_negative_int(self.tokens_out, "tokens_out")
        ms = _require_non_negative_float(self.wall_clock_ms, "wall_clock_ms")
        object.__setattr__(self, "wall_clock_ms", ms)
        if not isinstance(self.outcome_verified, bool):
            raise TypeError("outcome_verified must be a bool")
        _require_non_empty_str(self.timestamp_utc, "timestamp_utc")
        _require_non_empty_str(self.schema_version, "schema_version")
        mast_tuple = tuple(_require_str_list(self.mast_tags, "mast_tags"))
        object.__setattr__(self, "mast_tags", mast_tuple)
        for attr_name in _OPTIONAL_ATTRIBUTION_STR_FIELDS:
            if not isinstance(getattr(self, attr_name), str):
                raise TypeError(f"{attr_name} must be a string")
        overlay_tuple = tuple(_require_str_list(self.overlay_ids, "overlay_ids"))
        object.__setattr__(self, "overlay_ids", overlay_tuple)

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serializable dictionary."""
        payload: dict[str, Any] = {
            "trace_signature_hash": self.trace_signature_hash,
            "tier": self.tier,
            "perception_input_hash": self.perception_input_hash,
            "perception_diff_bytes": self.perception_diff_bytes,
            "read_set_keys": list(self.read_set_keys),
            "binding_classification": self.binding_classification.to_dict(),
            "guard_result": self.guard_result,
            "bailout_reason": self.bailout_reason,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "wall_clock_ms": self.wall_clock_ms,
            "outcome_verified": self.outcome_verified,
            "timestamp_utc": self.timestamp_utc,
            "schema_version": self.schema_version,
            "mast_tags": list(self.mast_tags),
        }
        if self.role_id:
            payload["role_id"] = self.role_id
        if self.overlay_ids:
            payload["overlay_ids"] = list(self.overlay_ids)
        if self.topology:
            payload["topology"] = self.topology
        if self.reflex_id:
            payload["reflex_id"] = self.reflex_id
        if self.wave_id:
            payload["wave_id"] = self.wave_id
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CognitiveTraceRecord:
        """Construct a validated CognitiveTraceRecord from a mapping."""
        if not isinstance(data, Mapping):
            raise ValueError("trace record must be a mapping")
        binding_raw = data.get("binding_classification")
        binding = (
            binding_raw
            if isinstance(binding_raw, BindingClassification)
            else BindingClassification.from_dict(binding_raw)
        )
        overlay_raw = data.get("overlay_ids")
        overlay_ids: Any = () if overlay_raw is None else overlay_raw
        return cls(
            trace_signature_hash=data["trace_signature_hash"],
            tier=data["tier"],
            perception_input_hash=data["perception_input_hash"],
            perception_diff_bytes=data["perception_diff_bytes"],
            read_set_keys=data["read_set_keys"],
            binding_classification=binding,
            guard_result=data["guard_result"],
            bailout_reason=data.get("bailout_reason"),
            tokens_in=data.get("tokens_in", 0),
            tokens_out=data.get("tokens_out", 0),
            wall_clock_ms=data.get("wall_clock_ms", 0.0),
            outcome_verified=data.get("outcome_verified", False),
            timestamp_utc=data.get("timestamp_utc", utc_now_iso()),
            schema_version=data.get("schema_version", SCHEMA_VERSION),
            mast_tags=tuple(data.get("mast_tags", ())),
            role_id=data.get("role_id", ""),
            overlay_ids=overlay_ids,
            topology=data.get("topology", ""),
            reflex_id=data.get("reflex_id", ""),
            wave_id=data.get("wave_id", ""),
        )


@dataclass(frozen=True)
class AttributionSlice:
    """Per-slice performance and causal attribution summary."""

    dimension: str  # "overlay" | "topology" | "reflex" | "role"
    key: str
    trace_count: int
    verified_count: int
    pass_rate: float
    bailout_rate: float
    mean_tokens: float
    mean_wall_clock_ms: float
    lift_vs_baseline: float
    causal_shapley: float
    causal_direction: str  # "win_driver" | "regression_driver" | "neutral"
    mast_tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.dimension not in VALID_ATTRIBUTION_DIMENSIONS:
            raise ValueError(
                f"dimension must be one of {VALID_ATTRIBUTION_DIMENSIONS}, got {self.dimension!r}"
            )
        _require_non_empty_str(self.key, "key")
        _require_non_negative_int(self.trace_count, "trace_count")
        _require_non_negative_int(self.verified_count, "verified_count")
        object.__setattr__(
            self, "pass_rate", _require_non_negative_float(self.pass_rate, "pass_rate")
        )
        object.__setattr__(
            self,
            "bailout_rate",
            _require_non_negative_float(self.bailout_rate, "bailout_rate"),
        )
        object.__setattr__(
            self,
            "mean_tokens",
            _require_non_negative_float(self.mean_tokens, "mean_tokens"),
        )
        object.__setattr__(
            self,
            "mean_wall_clock_ms",
            _require_non_negative_float(self.mean_wall_clock_ms, "mean_wall_clock_ms"),
        )
        object.__setattr__(
            self,
            "lift_vs_baseline",
            _require_finite_float(self.lift_vs_baseline, "lift_vs_baseline"),
        )
        object.__setattr__(
            self,
            "causal_shapley",
            _require_finite_float(self.causal_shapley, "causal_shapley"),
        )
        if self.causal_direction not in VALID_CAUSAL_DIRECTIONS:
            raise ValueError(
                f"causal_direction must be one of {VALID_CAUSAL_DIRECTIONS}, got {self.causal_direction!r}"
            )
        mast_tuple = tuple(_require_str_list(self.mast_tags, "mast_tags"))
        object.__setattr__(self, "mast_tags", mast_tuple)

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serializable dictionary."""
        return {
            "dimension": self.dimension,
            "key": self.key,
            "trace_count": self.trace_count,
            "verified_count": self.verified_count,
            "pass_rate": self.pass_rate,
            "bailout_rate": self.bailout_rate,
            "mean_tokens": self.mean_tokens,
            "mean_wall_clock_ms": self.mean_wall_clock_ms,
            "lift_vs_baseline": self.lift_vs_baseline,
            "causal_shapley": self.causal_shapley,
            "causal_direction": self.causal_direction,
            "mast_tags": list(self.mast_tags),
        }


def load_mixed_trace_events(path: str | Path) -> list[dict[str, Any]]:
    """Load mixed CognitiveTraceRecord and hook events from a JSONL ledger safely."""
    resolved = Path(path)
    if not resolved.exists() or resolved.is_dir():
        return []

    events: list[dict[str, Any]] = []
    with resolved.open("rb") as handle:
        for line_no, raw_bytes in enumerate(handle, start=1):
            if line_no == 1 and raw_bytes.startswith(b"\xef\xbb\xbf"):
                raw_bytes = raw_bytes[3:]
            try:
                raw_line = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue

            try:
                rec = CognitiveTraceRecord.from_dict(parsed)
                events.append({**rec.to_dict(), "record_kind": "cognitive_trace"})
                continue
            except (KeyError, TypeError, ValueError):
                pass

            event_type_raw = parsed.get("event_type")
            tool_name_raw = parsed.get("tool_name")
            signature_raw = parsed.get("signature")
            has_hook_key = any(
                isinstance(val, str) and bool(val.strip())
                for val in (event_type_raw, tool_name_raw, signature_raw)
            )
            if not has_hook_key:
                continue

            meta_raw = parsed.get("metadata")
            metadata = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}
            status_raw = parsed.get("status")
            status = (
                status_raw
                if isinstance(status_raw, str) and status_raw.strip()
                else "unknown"
            )
            schema_raw = parsed.get("schema_version")
            schema_version = (
                schema_raw
                if isinstance(schema_raw, str) and schema_raw.strip()
                else SCHEMA_VERSION
            )
            ts_utc = _first_non_empty_str(
                parsed.get("ts_utc"), parsed.get("timestamp_utc")
            )

            normalized: dict[str, Any] = {
                "record_kind": "hook_event",
                "event_type": event_type_raw if isinstance(event_type_raw, str) else "",
                "tool_name": tool_name_raw if isinstance(tool_name_raw, str) else "",
                "signature": signature_raw if isinstance(signature_raw, str) else "",
                "duration_ms": _safe_optional_duration_ms(parsed.get("duration_ms")),
                "status": status,
                "ts_utc": ts_utc,
                "schema_version": schema_version,
                "metadata": metadata,
            }

            for attr_name in _OPTIONAL_ATTRIBUTION_STR_FIELDS:
                attr_val = _first_non_empty_str(
                    parsed.get(attr_name), metadata.get(attr_name)
                )
                if attr_val:
                    normalized[attr_name] = attr_val

            overlay_source = (
                parsed.get("overlay_ids")
                if parsed.get("overlay_ids") is not None
                else metadata.get("overlay_ids")
            )
            overlay_tuple = _extract_clean_str_tuple(overlay_source)
            if overlay_tuple:
                normalized["overlay_ids"] = list(overlay_tuple)

            events.append(normalized)

    return events


@dataclass(frozen=True)
class ObserverOutcome:
    """Result of a non-fatal telemetry recording attempt."""

    recorded: bool
    error: str | None = None


@dataclass(frozen=True)
class ReadResult:
    """Records read from a ledger along with skip/error diagnostics."""

    records: list[CognitiveTraceRecord]
    skipped_lines: int
    errors: list[str]


class CognitiveTraceLedger:
    """Append-only JSONL ledger for CognitiveTraceRecord entries."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        root: str | Path | None = None,
    ) -> None:
        if path is None:
            resolved = DEFAULT_LEDGER_RELPATH
        else:
            resolved = Path(path)
        if root is not None and not resolved.is_absolute():
            resolved = Path(root) / resolved
        self._path = resolved

    @property
    def path(self) -> Path:
        """Filesystem path to the backing JSONL ledger."""
        return self._path

    def append(self, record: CognitiveTraceRecord) -> None:
        """Append *record* as a single canonical JSON line and fsync."""
        if not isinstance(record, CognitiveTraceRecord):
            raise TypeError("record must be a CognitiveTraceRecord")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        line = canonical_json(record.to_dict()) + "\n"
        with self._path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    def record_safely(self, record: CognitiveTraceRecord) -> ObserverOutcome:
        """Append *record*, catching all exceptions so callers never crash."""
        try:
            self.append(record)
            return ObserverOutcome(recorded=True, error=None)
        except Exception as exc:  # noqa: BLE001
            return ObserverOutcome(recorded=False, error=safe_exc_str(exc))

    @staticmethod
    def observe_safely(
        callback: Callable[[CognitiveTraceRecord], Any],
        record: CognitiveTraceRecord,
    ) -> ObserverOutcome:
        """Invoke *callback* with *record*, catching all exceptions."""
        try:
            callback(record)
            return ObserverOutcome(recorded=True, error=None)
        except Exception as exc:  # noqa: BLE001
            return ObserverOutcome(recorded=False, error=safe_exc_str(exc))

    def read_records_with_diagnostics(self) -> ReadResult:
        """Read all valid records from the ledger, skipping malformed lines."""
        if not self._path.exists():
            return ReadResult(records=[], skipped_lines=0, errors=[])

        records: list[CognitiveTraceRecord] = []
        skipped_lines = 0
        errors: list[str] = []

        with self._path.open("rb") as handle:
            for line_no, raw_bytes in enumerate(handle, start=1):
                if line_no == 1 and raw_bytes.startswith(b"\xef\xbb\xbf"):
                    raw_bytes = raw_bytes[3:]
                try:
                    raw_line = raw_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    skipped_lines += 1
                    errors.append(f"line {line_no}: invalid UTF-8 ({exc})")
                    continue
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    skipped_lines += 1
                    errors.append(f"line {line_no}: invalid JSON ({exc.msg})")
                    continue
                if not isinstance(parsed, dict):
                    skipped_lines += 1
                    errors.append(f"line {line_no}: expected JSON object")
                    continue
                try:
                    records.append(CognitiveTraceRecord.from_dict(parsed))
                except (KeyError, TypeError, ValueError) as exc:
                    skipped_lines += 1
                    errors.append(f"line {line_no}: schema error ({exc})")
        return ReadResult(records=records, skipped_lines=skipped_lines, errors=errors)

    def read_records(self) -> list[CognitiveTraceRecord]:
        """Return all valid records from the ledger."""
        return self.read_records_with_diagnostics().records

    def read_all(self) -> list[dict[str, Any]]:
        """Return all cognitive trace and hook events from the ledger."""
        return load_mixed_trace_events(self._path)


@dataclass(frozen=True)
class SpendDecision:
    """Preflight decision returned by SpendBudgetGate."""

    allowed: bool
    reason: str
    estimated_microdollars: int
    estimated_tokens: int
    remaining_microdollars: int
    remaining_tokens: int


class SpendBudgetGate:
    """Exact integer microdollar (1 USD = 1_000_000 microdollars) and token gate."""

    def __init__(
        self,
        max_microdollars: int,
        max_tokens: int,
        *,
        max_per_call_microdollars: int | None = None,
        max_per_call_tokens: int | None = None,
    ) -> None:
        self._max_microdollars = _require_non_negative_int(
            max_microdollars, "max_microdollars"
        )
        self._max_tokens = _require_non_negative_int(max_tokens, "max_tokens")
        self._max_per_call_microdollars = (
            None
            if max_per_call_microdollars is None
            else _require_non_negative_int(
                max_per_call_microdollars, "max_per_call_microdollars"
            )
        )
        self._max_per_call_tokens = (
            None
            if max_per_call_tokens is None
            else _require_non_negative_int(max_per_call_tokens, "max_per_call_tokens")
        )
        self._spent_microdollars = 0
        self._spent_tokens = 0

    @property
    def max_microdollars(self) -> int:
        return self._max_microdollars

    @property
    def max_tokens(self) -> int:
        return self._max_tokens

    @property
    def spent_microdollars(self) -> int:
        return self._spent_microdollars

    @property
    def spent_tokens(self) -> int:
        return self._spent_tokens

    @property
    def remaining_microdollars(self) -> int:
        return max(0, self._max_microdollars - self._spent_microdollars)

    @property
    def remaining_tokens(self) -> int:
        return max(0, self._max_tokens - self._spent_tokens)

    def check_preflight(
        self,
        estimated_microdollars: int | Decimal,
        estimated_tokens: int,
    ) -> SpendDecision:
        """Check whether an estimated call fits within per-call and total budgets."""
        est_micro = _to_non_negative_microdollars(
            estimated_microdollars, "estimated_microdollars"
        )
        est_tok = _require_non_negative_int(estimated_tokens, "estimated_tokens")
        rem_micro = self.remaining_microdollars
        rem_tok = self.remaining_tokens

        if (
            self._max_per_call_microdollars is not None
            and est_micro > self._max_per_call_microdollars
        ):
            return SpendDecision(
                allowed=False,
                reason="per_call_microdollar_limit_exceeded",
                estimated_microdollars=est_micro,
                estimated_tokens=est_tok,
                remaining_microdollars=rem_micro,
                remaining_tokens=rem_tok,
            )
        if (
            self._max_per_call_tokens is not None
            and est_tok > self._max_per_call_tokens
        ):
            return SpendDecision(
                allowed=False,
                reason="per_call_token_limit_exceeded",
                estimated_microdollars=est_micro,
                estimated_tokens=est_tok,
                remaining_microdollars=rem_micro,
                remaining_tokens=rem_tok,
            )
        if self._spent_microdollars + est_micro > self._max_microdollars:
            return SpendDecision(
                allowed=False,
                reason="microdollar_budget_exceeded",
                estimated_microdollars=est_micro,
                estimated_tokens=est_tok,
                remaining_microdollars=rem_micro,
                remaining_tokens=rem_tok,
            )
        if self._spent_tokens + est_tok > self._max_tokens:
            return SpendDecision(
                allowed=False,
                reason="token_budget_exceeded",
                estimated_microdollars=est_micro,
                estimated_tokens=est_tok,
                remaining_microdollars=rem_micro,
                remaining_tokens=rem_tok,
            )
        return SpendDecision(
            allowed=True,
            reason="ok",
            estimated_microdollars=est_micro,
            estimated_tokens=est_tok,
            remaining_microdollars=rem_micro,
            remaining_tokens=rem_tok,
        )

    def commit_spend(
        self,
        actual_microdollars: int | Decimal,
        actual_tokens: int,
    ) -> None:
        """Record actual spend against the cumulative budget counters."""
        act_micro = _to_non_negative_microdollars(
            actual_microdollars, "actual_microdollars"
        )
        act_tok = _require_non_negative_int(actual_tokens, "actual_tokens")
        self._spent_microdollars += act_micro
        self._spent_tokens += act_tok


@dataclass(frozen=True)
class SignatureSummary:
    """Aggregated profiling metrics and tier recommendation for a trace signature."""

    trace_signature_hash: str
    total_count: int
    verified_count: int
    pass_rate: float
    unique_branch_variants: int
    max_residual_llm_slots: int
    latest_residual_llm_slots: int
    tier2_call_count: int
    rolling_20_bailout_rate: float
    total_tokens_in: int
    total_tokens_out: int
    mean_wall_clock_ms: float
    latest_tier: str
    tier2_promotion_eligible: bool
    tier2_demotion_triggered: bool
    recommended_tier: str

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serializable dictionary."""
        return {
            "trace_signature_hash": self.trace_signature_hash,
            "total_count": self.total_count,
            "verified_count": self.verified_count,
            "pass_rate": self.pass_rate,
            "unique_branch_variants": self.unique_branch_variants,
            "max_residual_llm_slots": self.max_residual_llm_slots,
            "latest_residual_llm_slots": self.latest_residual_llm_slots,
            "tier2_call_count": self.tier2_call_count,
            "rolling_20_bailout_rate": self.rolling_20_bailout_rate,
            "total_tokens_in": self.total_tokens_in,
            "total_tokens_out": self.total_tokens_out,
            "mean_wall_clock_ms": self.mean_wall_clock_ms,
            "latest_tier": self.latest_tier,
            "tier2_promotion_eligible": self.tier2_promotion_eligible,
            "tier2_demotion_triggered": self.tier2_demotion_triggered,
            "recommended_tier": self.recommended_tier,
        }


def summarize_traces(
    records: Sequence[CognitiveTraceRecord | Mapping[str, Any]],
) -> dict[str, SignatureSummary]:
    """Group *records* by signature and compute SignatureSummary values."""
    verified_statuses = {"ok", "success", "passed", "allow"}
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        if isinstance(rec, CognitiveTraceRecord):
            grouped[rec.trace_signature_hash].append(
                {
                    "verified": bool(
                        rec.outcome_verified and rec.guard_result != "bailout"
                    ),
                    "guard_result": rec.guard_result,
                    "read_set_keys": rec.read_set_keys,
                    "residual_llm_slots": rec.binding_classification.residual_llm_slots,
                    "tier": rec.tier,
                    "tokens_in": rec.tokens_in,
                    "tokens_out": rec.tokens_out,
                    "wall_clock_ms": float(rec.wall_clock_ms),
                }
            )
            continue

        meta = rec.get("metadata") if isinstance(rec.get("metadata"), Mapping) else {}
        sig = (
            _first_non_empty_str(
                rec.get("trace_signature_hash"),
                rec.get("signature"),
                rec.get("command_skeleton"),
                meta.get("command_skeleton"),
                rec.get("tool_name"),
                rec.get("event_type"),
            )
            or "unknown_hook"
        )
        guard_result = str(rec.get("guard_result") or "").strip().lower()
        status = str(rec.get("status") or "").strip().lower()
        exit_code = rec.get("exit_code", meta.get("exit_code"))
        if isinstance(rec.get("outcome_verified"), bool):
            verified = rec["outcome_verified"] and guard_result != "bailout"
        else:
            verified = (
                status in verified_statuses or exit_code == 0
            ) and guard_result != "bailout"

        raw_read_keys = rec.get("read_set_keys")
        read_set_keys = (
            tuple(str(k) for k in raw_read_keys)
            if isinstance(raw_read_keys, (list, tuple))
            else ()
        )
        bc = rec.get("binding_classification")
        residual_raw = bc.get("residual_llm_slots") if isinstance(bc, Mapping) else 0
        residual_llm_slots = (
            int(residual_raw)
            if isinstance(residual_raw, (int, float))
            and not isinstance(residual_raw, bool)
            else 0
        )
        tier = _first_non_empty_str(rec.get("tier")) or "T3"
        tokens_in_raw = rec.get("tokens_in")
        tokens_in = (
            int(tokens_in_raw)
            if isinstance(tokens_in_raw, (int, float))
            and not isinstance(tokens_in_raw, bool)
            else 0
        )
        tokens_out_raw = rec.get("tokens_out")
        tokens_out = (
            int(tokens_out_raw)
            if isinstance(tokens_out_raw, (int, float))
            and not isinstance(tokens_out_raw, bool)
            else 0
        )
        wall_raw = rec.get("wall_clock_ms")
        if wall_raw is None:
            wall_raw = rec.get("duration_ms")
        wall_clock_ms = (
            float(wall_raw)
            if isinstance(wall_raw, (int, float)) and not isinstance(wall_raw, bool)
            else 0.0
        )
        grouped[sig].append(
            {
                "verified": verified,
                "guard_result": guard_result,
                "read_set_keys": read_set_keys,
                "residual_llm_slots": residual_llm_slots,
                "tier": tier,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "wall_clock_ms": wall_clock_ms,
            }
        )

    summaries: dict[str, SignatureSummary] = {}
    for sig, recs in grouped.items():
        total_count = len(recs)
        verified_count = sum(1 for r in recs if r["verified"])
        pass_rate = verified_count / total_count if total_count > 0 else 0.0
        unique_branch_variants = len({r["read_set_keys"] for r in recs})
        max_residual_llm_slots = max(r["residual_llm_slots"] for r in recs)
        latest = recs[-1]
        latest_residual_llm_slots = latest["residual_llm_slots"]

        t2_recs = [r for r in recs if r["tier"] == "T2"]
        tier2_call_count = len(t2_recs)
        if tier2_call_count > 0:
            window = t2_recs[-DEMOTION_WINDOW_SIZE:]
            bailouts = sum(1 for r in window if r["guard_result"] == "bailout")
            rolling_20_bailout_rate = bailouts / len(window)
        else:
            rolling_20_bailout_rate = 0.0

        total_tokens_in = sum(r["tokens_in"] for r in recs)
        total_tokens_out = sum(r["tokens_out"] for r in recs)
        mean_wall_clock_ms = sum(r["wall_clock_ms"] for r in recs) / total_count
        latest_tier = latest["tier"]

        tier2_promotion_eligible = (
            total_count >= PROMOTION_MIN_COUNT
            and pass_rate >= PROMOTION_MIN_PASS_RATE
            and max_residual_llm_slots <= PROMOTION_MAX_RESIDUAL_SLOTS
            and unique_branch_variants <= PROMOTION_MAX_BRANCH_VARIANTS
        )
        tier2_demotion_triggered = (
            tier2_call_count > 0 and rolling_20_bailout_rate > DEMOTION_MAX_BAILOUT_RATE
        )
        if tier2_demotion_triggered:
            recommended_tier = "T3"
        elif tier2_promotion_eligible:
            recommended_tier = "T2"
        else:
            recommended_tier = latest_tier

        summaries[sig] = SignatureSummary(
            trace_signature_hash=sig,
            total_count=total_count,
            verified_count=verified_count,
            pass_rate=pass_rate,
            unique_branch_variants=unique_branch_variants,
            max_residual_llm_slots=max_residual_llm_slots,
            latest_residual_llm_slots=latest_residual_llm_slots,
            tier2_call_count=tier2_call_count,
            rolling_20_bailout_rate=rolling_20_bailout_rate,
            total_tokens_in=total_tokens_in,
            total_tokens_out=total_tokens_out,
            mean_wall_clock_ms=mean_wall_clock_ms,
            latest_tier=latest_tier,
            tier2_promotion_eligible=tier2_promotion_eligible,
            tier2_demotion_triggered=tier2_demotion_triggered,
            recommended_tier=recommended_tier,
        )

    return summaries


class CognitiveProfiler:
    """High-level interface for summarizing traces and querying tier transitions."""

    def __init__(self, ledger: CognitiveTraceLedger | None = None) -> None:
        self._ledger = ledger if ledger is not None else CognitiveTraceLedger()

    def _resolve_records(
        self,
        records: Sequence[CognitiveTraceRecord] | None,
    ) -> Sequence[CognitiveTraceRecord]:
        if records is not None:
            return records
        return self._ledger.read_records()

    def summarize(
        self,
        records: Sequence[CognitiveTraceRecord] | None = None,
    ) -> dict[str, SignatureSummary]:
        """Return per-signature summaries for *records* or the backing ledger."""
        return summarize_traces(self._resolve_records(records))

    def promotion_candidates(
        self,
        records: Sequence[CognitiveTraceRecord] | None = None,
    ) -> list[SignatureSummary]:
        """Return summaries eligible for promotion to Tier 2."""
        return [
            summary
            for summary in self.summarize(records).values()
            if summary.tier2_promotion_eligible
        ]

    def demotion_alerts(
        self,
        records: Sequence[CognitiveTraceRecord] | None = None,
    ) -> list[SignatureSummary]:
        """Return summaries whose rolling Tier 2 bailout rate triggers demotion."""
        return [
            summary
            for summary in self.summarize(records).values()
            if summary.tier2_demotion_triggered
        ]

    def mine_mast_bottlenecks(
        self,
        records: Sequence[CognitiveTraceRecord] | None = None,
    ) -> list[dict[str, Any]]:
        """Aggregate MAST friction summaries over cognitive trace records."""
        resolved = self._resolve_records(records)
        grouped: dict[str, list[CognitiveTraceRecord]] = defaultdict(list)
        for rec in resolved:
            tags = list(rec.mast_tags)
            if not tags:
                if rec.guard_result == "bailout" or rec.bailout_reason:
                    tags.append("guard_bailout")
                if rec.wall_clock_ms >= 5000.0:
                    tags.append("high_latency")
            for tag in tags:
                if tag and tag != "none":
                    grouped[tag].append(rec)

        summaries: list[dict[str, Any]] = []
        for tag, tag_records in grouped.items():
            total_tokens = sum(r.tokens_in + r.tokens_out for r in tag_records)
            total_wall_ms = sum(r.wall_clock_ms for r in tag_records)
            bailout_count = sum(1 for r in tag_records if r.guard_result == "bailout")
            bailout_reasons = sorted(
                {r.bailout_reason for r in tag_records if r.bailout_reason}
            )
            summaries.append(
                {
                    "mast_tag": tag,
                    "occurrence_count": len(tag_records),
                    "total_tokens": total_tokens,
                    "total_wall_clock_ms": round(total_wall_ms, 3),
                    "bailout_count": bailout_count,
                    "bailout_reasons": bailout_reasons,
                    "sample_signatures": [r.trace_signature_hash for r in tag_records[:5]],
                }
            )

        summaries.sort(
            key=lambda item: (
                -item["occurrence_count"],
                -item["total_tokens"],
                item["mast_tag"],
            )
        )
        return summaries

    @staticmethod
    def _normalize_record_entry(
        item: CognitiveTraceRecord | Mapping[str, Any],
        index: int,
    ) -> dict[str, Any] | None:
        if isinstance(item, CognitiveTraceRecord):
            rec = item
            tags = list(_extract_clean_str_tuple(rec.mast_tags))
            if not tags:
                if rec.guard_result == "bailout" or rec.bailout_reason:
                    tags.append("guard_bailout")
                if rec.wall_clock_ms >= 5000.0:
                    tags.append("high_latency")
            is_verified = bool(rec.outcome_verified and rec.guard_result != "bailout")
            return {
                "entry_kind": "cognitive_trace",
                "trace_id": f"{rec.trace_signature_hash}:{rec.timestamp_utc}",
                "wave_id": rec.wave_id,
                "role_id": rec.role_id,
                "overlay_ids": _extract_clean_str_tuple(rec.overlay_ids),
                "topology": rec.topology,
                "reflex_id": rec.reflex_id
                if rec.reflex_id
                else f"{rec.tier}:{rec.trace_signature_hash}",
                "tier": rec.tier or "default",
                "verified": 1.0 if is_verified else 0.0,
                "is_verified_bool": is_verified,
                "bailout": 1.0 if rec.guard_result == "bailout" else 0.0,
                "tokens": float(rec.tokens_in + rec.tokens_out),
                "wall_clock_ms": float(rec.wall_clock_ms),
                "cost_usd": 0.0,
                "mast_tags": tags,
                "has_spurious": False,
                "spurious_correlate": None,
            }

        if not isinstance(item, Mapping):
            return None

        try:
            rec = CognitiveTraceRecord.from_dict(item)
        except (KeyError, TypeError, ValueError):
            rec = None
        if rec is not None:
            return CognitiveProfiler._normalize_record_entry(rec, index)

        meta_raw = item.get("metadata")
        meta = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}
        is_hook = item.get("record_kind") == "hook_event" or any(
            isinstance(item.get(k), str) and bool(item[k].strip())
            for k in ("event_type", "tool_name", "signature")
        )
        if is_hook:
            status = str(item.get("status") or "unknown").strip().lower()
            if status in _HOOK_PASS_STATUSES:
                verified = 1.0
                is_verified = True
                bailout = 0.0
            elif status in _HOOK_BAILOUT_STATUSES:
                verified = 0.0
                is_verified = False
                bailout = 1.0
            else:
                verified = 0.0
                is_verified = False
                bailout = 0.0
            wall_ms = _safe_optional_duration_ms(item.get("duration_ms")) or 0.0
            reflex_id = _first_non_empty_str(
                item.get("reflex_id"),
                meta.get("reflex_id"),
                item.get("tool_reflex"),
                meta.get("tool_reflex"),
                item.get("signature"),
                item.get("tool_name"),
            )
            trace_id = (
                _first_non_empty_str(
                    item.get("trace_id"), item.get("signature"), item.get("tool_name")
                )
                or f"hook-{index}"
            )
            entry_kind = "hook_event"
        else:
            return CognitiveProfiler._normalize_role_outcome(item, index)

        tokens_total = item.get("total_tokens", meta.get("total_tokens"))
        if not isinstance(tokens_total, bool) and isinstance(tokens_total, (int, float)):
            tokens = _safe_non_neg_float(tokens_total, 0.0)
        else:
            tokens = _safe_non_neg_float(item.get("tokens_in"), 0.0) + _safe_non_neg_float(
                item.get("tokens_out"), 0.0
            )

        overlay_raw = (
            item.get("overlay_ids")
            if item.get("overlay_ids") is not None
            else item.get("overlay")
            if item.get("overlay") is not None
            else item.get("specialization_overlay")
            if item.get("specialization_overlay") is not None
            else meta.get("overlay_ids")
            if meta.get("overlay_ids") is not None
            else meta.get("overlay")
            if meta.get("overlay") is not None
            else meta.get("specialization_overlay")
        )
        has_spurious = "spurious_correlate" in item or "spurious_correlate" in meta
        spurious_val = (
            item.get("spurious_correlate")
            if "spurious_correlate" in item
            else meta.get("spurious_correlate")
        )
        mast_source = (
            item.get("mast_tags")
            if item.get("mast_tags") is not None
            else meta.get("mast_tags")
        )

        return {
            "entry_kind": entry_kind,
            "trace_id": trace_id,
            "wave_id": _first_non_empty_str(item.get("wave_id"), meta.get("wave_id")),
            "role_id": _first_non_empty_str(
                item.get("role_id"),
                meta.get("role_id"),
                item.get("role"),
                meta.get("role"),
            ),
            "overlay_ids": _extract_clean_str_tuple(overlay_raw),
            "topology": _first_non_empty_str(
                item.get("topology"),
                meta.get("topology"),
                item.get("decomposition_topology"),
                meta.get("decomposition_topology"),
            ),
            "reflex_id": reflex_id,
            "tier": _first_non_empty_str(
                item.get("tier"),
                meta.get("tier"),
                item.get("model_tier"),
                meta.get("model_tier"),
            )
            or "default",
            "verified": verified,
            "is_verified_bool": is_verified,
            "bailout": bailout,
            "tokens": tokens,
            "wall_clock_ms": wall_ms,
            "cost_usd": _safe_non_neg_float(
                item.get("cost_usd", meta.get("cost_usd")), 0.0
            ),
            "mast_tags": list(_extract_clean_str_tuple(mast_source)),
            "has_spurious": has_spurious,
            "spurious_correlate": spurious_val,
        }

    @staticmethod
    def _normalize_role_outcome(
        item: Mapping[str, Any],
        index: int,
    ) -> dict[str, Any] | None:
        if not isinstance(item, Mapping):
            return None
        meta_raw = item.get("metadata")
        meta = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}

        role_id = _first_non_empty_str(
            item.get("role_id"),
            meta.get("role_id"),
            item.get("role"),
            meta.get("role"),
        )
        overlay_raw = (
            item.get("overlay_ids")
            if item.get("overlay_ids") is not None
            else item.get("overlay")
            if item.get("overlay") is not None
            else item.get("specialization_overlay")
            if item.get("specialization_overlay") is not None
            else meta.get("overlay_ids")
            if meta.get("overlay_ids") is not None
            else meta.get("overlay")
            if meta.get("overlay") is not None
            else meta.get("specialization_overlay")
        )
        topology = _first_non_empty_str(
            item.get("topology"),
            meta.get("topology"),
            item.get("decomposition_topology"),
            meta.get("decomposition_topology"),
        )
        reflex_id = _first_non_empty_str(
            item.get("reflex_id"),
            meta.get("reflex_id"),
            item.get("tool_reflex"),
            meta.get("tool_reflex"),
        )

        if (
            "pass_rate" in item
            and not isinstance(item["pass_rate"], bool)
            and isinstance(item["pass_rate"], (int, float))
            and math.isfinite(float(item["pass_rate"]))
        ):
            verified = max(0.0, min(1.0, float(item["pass_rate"])))
            is_verified = verified >= 0.5
        elif "verified_pass" in item:
            is_verified = bool(item["verified_pass"])
            verified = 1.0 if is_verified else 0.0
        elif "outcome_verified" in item:
            is_verified = bool(item["outcome_verified"])
            verified = 1.0 if is_verified else 0.0
        elif (
            "outcome" in item
            and not isinstance(item["outcome"], bool)
            and isinstance(item["outcome"], (int, float))
            and math.isfinite(float(item["outcome"]))
        ):
            verified = max(0.0, min(1.0, float(item["outcome"])))
            is_verified = verified >= 0.5
        else:
            verified = 0.0
            is_verified = False

        if "bailout" in item:
            bailout = 1.0 if bool(item["bailout"]) else 0.0
        elif item.get("guard_result") == "bailout":
            bailout = 1.0
        elif (
            "bailout_rate" in item
            and not isinstance(item["bailout_rate"], bool)
            and isinstance(item["bailout_rate"], (int, float))
            and math.isfinite(float(item["bailout_rate"]))
        ):
            bailout = max(0.0, min(1.0, float(item["bailout_rate"])))
        else:
            bailout = 0.0

        tokens_total = item.get("total_tokens")
        if not isinstance(tokens_total, bool) and isinstance(tokens_total, (int, float)):
            tokens = _safe_non_neg_float(tokens_total, 0.0)
        else:
            tokens = _safe_non_neg_float(item.get("tokens_in"), 0.0) + _safe_non_neg_float(
                item.get("tokens_out"), 0.0
            )

        wall_ms_raw = item.get("wall_clock_ms")
        if not isinstance(wall_ms_raw, bool) and isinstance(wall_ms_raw, (int, float)):
            wall_ms = _safe_non_neg_float(wall_ms_raw, 0.0)
        else:
            wall_sec = item.get("wall_sec")
            if not isinstance(wall_sec, bool) and isinstance(wall_sec, (int, float)):
                wall_ms = _safe_non_neg_float(float(wall_sec) * 1000.0, 0.0)
            else:
                wall_ms = 0.0

        has_spurious = "spurious_correlate" in item or "spurious_correlate" in meta
        spurious_val = (
            item.get("spurious_correlate")
            if "spurious_correlate" in item
            else meta.get("spurious_correlate")
        )
        mast_source = (
            item.get("mast_tags")
            if item.get("mast_tags") is not None
            else meta.get("mast_tags")
        )
        trace_id = (
            _first_non_empty_str(item.get("trace_id"))
            or f"role-{role_id or index}-{index}"
        )

        return {
            "entry_kind": "role_outcome",
            "trace_id": trace_id,
            "wave_id": _first_non_empty_str(item.get("wave_id"), meta.get("wave_id")),
            "role_id": role_id,
            "overlay_ids": _extract_clean_str_tuple(overlay_raw),
            "topology": topology,
            "reflex_id": reflex_id,
            "tier": _first_non_empty_str(
                item.get("tier"),
                meta.get("tier"),
                item.get("model_tier"),
                meta.get("model_tier"),
            )
            or "default",
            "verified": verified,
            "is_verified_bool": is_verified,
            "bailout": bailout,
            "tokens": tokens,
            "wall_clock_ms": wall_ms,
            "cost_usd": _safe_non_neg_float(
                item.get("cost_usd", meta.get("cost_usd")), 0.0
            ),
            "mast_tags": list(_extract_clean_str_tuple(mast_source)),
            "has_spurious": has_spurious,
            "spurious_correlate": spurious_val,
        }

    @staticmethod
    def _extract_causal_entry(
        entry: Any,
    ) -> tuple[float, str | None] | None:
        if isinstance(entry, Mapping):
            shap_raw = None
            for field_name in ("shapley_value", "mean_shapley", "shapley"):
                cand = entry.get(field_name)
                if (
                    not isinstance(cand, bool)
                    and isinstance(cand, (int, float))
                    and math.isfinite(float(cand))
                ):
                    shap_raw = float(cand)
                    break
            dir_raw = entry.get("direction") or entry.get("causal_direction")
        else:
            shap_raw = None
            for field_name in ("shapley_value", "mean_shapley", "shapley"):
                cand = getattr(entry, field_name, None)
                if (
                    not isinstance(cand, bool)
                    and isinstance(cand, (int, float))
                    and math.isfinite(float(cand))
                ):
                    shap_raw = float(cand)
                    break
            dir_raw = getattr(entry, "direction", None) or getattr(
                entry, "causal_direction", None
            )

        if shap_raw is None:
            return None
        direction = (
            dir_raw
            if isinstance(dir_raw, str) and dir_raw in VALID_CAUSAL_DIRECTIONS
            else None
        )
        return (shap_raw, direction)

    @classmethod
    def _extract_causal_lookups(
        cls,
        causal_report: Mapping[str, Any],
    ) -> tuple[
        dict[tuple[str, str], tuple[float, str | None]],
        dict[tuple[str, str], tuple[float, str | None]],
    ]:
        by_factor_lookup: dict[tuple[str, str], tuple[float, str | None]] = {}
        report_accum: dict[tuple[str, str], list[float]] = defaultdict(list)
        report_dirs: dict[tuple[str, str], str] = {}

        def _record_lookup(
            target: dict[tuple[str, str], tuple[float, str | None]],
            dim: str,
            raw_key: str,
            val: tuple[float, str | None],
        ) -> None:
            if not raw_key:
                return
            target[(dim, raw_key)] = val
            if dim == "overlay" and "," in raw_key:
                for part in raw_key.split(","):
                    part_clean = part.strip()
                    if part_clean and part_clean != "none" and (dim, part_clean) not in target:
                        target[(dim, part_clean)] = val

        by_factor = causal_report.get("by_factor")
        if isinstance(by_factor, Mapping):
            for k, v in by_factor.items():
                k_str = str(k)
                if isinstance(v, Mapping):
                    extracted = cls._extract_causal_entry(v)
                    if extracted is not None:
                        if ":" in k_str:
                            fk, name = k_str.split(":", 1)
                            dim = _FACTOR_KIND_TO_DIMENSION.get(fk, fk)
                            _record_lookup(by_factor_lookup, dim, name, extracted)
                        else:
                            _record_lookup(by_factor_lookup, "*", k_str, extracted)
                    else:
                        dim = _FACTOR_KIND_TO_DIMENSION.get(k_str, k_str)
                        for sub_k, sub_v in v.items():
                            sub_extracted = cls._extract_causal_entry(sub_v)
                            if sub_extracted is not None:
                                _record_lookup(
                                    by_factor_lookup, dim, str(sub_k), sub_extracted
                                )
                elif isinstance(v, (list, tuple)):
                    dim = _FACTOR_KIND_TO_DIMENSION.get(k_str, k_str)
                    for item in v:
                        item_extracted = cls._extract_causal_entry(item)
                        if item_extracted is None:
                            continue
                        name = (
                            item.get("name") or item.get("key")
                            if isinstance(item, Mapping)
                            else getattr(item, "name", None)
                        )
                        if isinstance(name, str) and name:
                            _record_lookup(by_factor_lookup, dim, name, item_extracted)
        elif isinstance(by_factor, (list, tuple)):
            for item in by_factor:
                item_extracted = cls._extract_causal_entry(item)
                if item_extracted is None:
                    continue
                if isinstance(item, Mapping):
                    fk = str(item.get("factor_kind") or item.get("dimension") or "")
                    name = str(item.get("name") or item.get("key") or "")
                else:
                    fk = str(getattr(item, "factor_kind", "") or "")
                    name = str(getattr(item, "name", "") or "")
                dim = _FACTOR_KIND_TO_DIMENSION.get(fk, fk or "*")
                _record_lookup(by_factor_lookup, dim, name, item_extracted)

        reports_raw = causal_report.get("reports")
        if isinstance(reports_raw, (list, tuple)):
            for rep in reports_raw:
                attrs = (
                    rep.get("attributions")
                    if isinstance(rep, Mapping)
                    else getattr(rep, "attributions", None)
                )
                if not isinstance(attrs, (list, tuple)):
                    continue
                for attr in attrs:
                    extracted = cls._extract_causal_entry(attr)
                    if extracted is None:
                        continue
                    if isinstance(attr, Mapping):
                        fk = str(attr.get("factor_kind") or "")
                        name = str(attr.get("name") or "")
                    else:
                        fk = str(getattr(attr, "factor_kind", "") or "")
                        name = str(getattr(attr, "name", "") or "")
                    dim = _FACTOR_KIND_TO_DIMENSION.get(fk, fk)
                    if not name:
                        continue
                    shap, direction = extracted
                    report_accum[(dim, name)].append(shap)
                    if direction is not None and (dim, name) not in report_dirs:
                        report_dirs[(dim, name)] = direction
                    if dim == "overlay" and "," in name:
                        for part in name.split(","):
                            part_clean = part.strip()
                            if part_clean and part_clean != "none":
                                report_accum[(dim, part_clean)].append(shap)
                                if (
                                    direction is not None
                                    and (dim, part_clean) not in report_dirs
                                ):
                                    report_dirs[(dim, part_clean)] = direction

        reports_lookup: dict[tuple[str, str], tuple[float, str | None]] = {
            key: (sum(vals) / len(vals), report_dirs.get(key))
            for key, vals in report_accum.items()
            if vals
        }
        return by_factor_lookup, reports_lookup

    @staticmethod
    def _build_rsi_signals(
        slices: Sequence[AttributionSlice],
        baseline: float,
        sanitize_fn: Callable[[str], str],
    ) -> list[dict[str, Any]]:
        signals: list[dict[str, Any]] = []
        for s in slices:
            if s.dimension == "overlay" and (
                s.causal_direction == "regression_driver" or s.lift_vs_baseline < -0.05
            ):
                action = "revert_overlay"
            elif s.dimension == "overlay" and (
                s.causal_direction == "win_driver"
                and s.pass_rate >= baseline
                and s.bailout_rate <= DEMOTION_MAX_BAILOUT_RATE
            ):
                action = "promote_overlay"
            elif s.dimension == "reflex" and (
                s.causal_direction == "regression_driver"
                or s.lift_vs_baseline < -0.05
                or s.bailout_rate > DEMOTION_MAX_BAILOUT_RATE
            ):
                action = "quarantine_reflex"
            elif s.dimension == "topology" and (
                s.causal_direction in ("regression_driver", "win_driver")
                or abs(s.lift_vs_baseline) >= 0.05
            ):
                action = "tune_topology"
            elif s.dimension == "role" and (
                s.causal_direction == "regression_driver" or s.lift_vs_baseline < -0.05
            ):
                action = "tune_topology"
            else:
                action = "hold_inconclusive"

            raw_rationale = (
                f"{s.dimension}={s.key}: action={action}, direction={s.causal_direction}, "
                f"shapley={s.causal_shapley:+.4f}, lift={s.lift_vs_baseline:+.4f}, "
                f"pass_rate={s.pass_rate:.4f}, bailout_rate={s.bailout_rate:.4f}, "
                f"n={s.trace_count}"
            )
            signals.append(
                {
                    "action": action,
                    "dimension": s.dimension,
                    "key": s.key,
                    "causal_shapley": s.causal_shapley,
                    "lift_vs_baseline": s.lift_vs_baseline,
                    "bailout_rate": s.bailout_rate,
                    "mast_tags": list(s.mast_tags),
                    "evidence_count": s.trace_count,
                    "rationale": sanitize_fn(raw_rationale),
                }
            )

        signals.sort(
            key=lambda sig: (
                _SIGNAL_PRIORITY[sig["action"]],
                -abs(sig["causal_shapley"]),
                -sig["evidence_count"],
                sig["dimension"],
                sig["key"],
            )
        )
        return signals

    def attribute_wave_performance(
        self,
        records: Sequence[CognitiveTraceRecord | Mapping[str, Any]] | None = None,
        *,
        role_outcomes: Sequence[Mapping[str, Any]] | None = None,
        wave_id: str = "",
        baseline_pass_rate: float | None = None,
        historical_traces: Sequence[Any] | None = None,
    ) -> dict[str, Any]:
        """Compute per-dimension performance slices and causal attribution for a wave."""
        from fractalpus.causal_replay import (
            attribute_wave_cohort,
            attribute_wave_outcome,  # noqa: F401
            sanitize_text,
        )

        if baseline_pass_rate is not None:
            baseline_override = _require_non_negative_float(
                baseline_pass_rate, "baseline_pass_rate"
            )
        else:
            baseline_override = None

        raw_records = (
            list(records) if records is not None else list(self._ledger.read_records())
        )
        entries: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_records):
            normalized = self._normalize_record_entry(item, idx)
            if normalized is not None:
                entries.append(normalized)

        if role_outcomes is not None:
            offset = len(entries)
            for idx, ro in enumerate(role_outcomes):
                normalized = self._normalize_role_outcome(ro, offset + idx)
                if normalized is not None:
                    entries.append(normalized)

        if wave_id:
            entries = [
                e for e in entries if not e["wave_id"] or e["wave_id"] == wave_id
            ]

        if wave_id:
            effective_wave_id = wave_id
        else:
            effective_wave_id = next(
                (e["wave_id"] for e in entries if e["wave_id"]), ""
            )

        total_records = len(entries)
        verified_count = sum(1 for e in entries if e["is_verified_bool"])
        overall_pass_rate = (
            sum(e["verified"] for e in entries) / total_records
            if total_records > 0
            else 0.0
        )
        baseline = (
            baseline_override if baseline_override is not None else overall_pass_rate
        )
        overall_bailout_rate = (
            sum(e["bailout"] for e in entries) / total_records
            if total_records > 0
            else 0.0
        )
        mean_tokens = (
            sum(e["tokens"] for e in entries) / total_records
            if total_records > 0
            else 0.0
        )
        mean_wall_clock_ms = (
            sum(e["wall_clock_ms"] for e in entries) / total_records
            if total_records > 0
            else 0.0
        )
        hook_event_count = sum(1 for e in entries if e["entry_kind"] == "hook_event")
        role_outcome_count = sum(
            1 for e in entries if e["entry_kind"] == "role_outcome"
        )

        grouped: dict[str, dict[str, list[dict[str, Any]]]] = {
            dim: defaultdict(list) for dim in VALID_ATTRIBUTION_DIMENSIONS
        }
        tier_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)

        for entry in entries:
            for ov in entry["overlay_ids"]:
                if ov and ov != "none":
                    grouped["overlay"][ov].append(entry)
            if entry["topology"]:
                grouped["topology"][entry["topology"]].append(entry)
            if entry["reflex_id"]:
                grouped["reflex"][entry["reflex_id"]].append(entry)
            if entry["role_id"]:
                grouped["role"][entry["role_id"]].append(entry)
            tier = entry["tier"]
            if tier and tier != "default":
                tier_groups[tier].append(entry)

        def _group_lift(dim: str, key: str) -> float:
            grp = grouped[dim].get(key)
            if not grp:
                return 0.0
            return (sum(e["verified"] for e in grp) / len(grp)) - baseline

        wave_records: list[dict[str, Any]] = []
        for entry in entries:
            overlay_ids = entry["overlay_ids"]
            overlay_val = ",".join(overlay_ids) if overlay_ids else "none"
            topo_val = entry["topology"] or "default"
            reflex_val = entry["reflex_id"] or "none"
            tier_val = entry["tier"] or "default"

            factor_effects: dict[str, float] = {}
            if overlay_ids:
                factor_effects["specialization_overlay"] = sum(
                    _group_lift("overlay", ov) for ov in overlay_ids
                ) / len(overlay_ids)
            if entry["topology"]:
                factor_effects["decomposition_topology"] = _group_lift(
                    "topology", topo_val
                )
            if entry["reflex_id"]:
                factor_effects["tool_reflex"] = _group_lift("reflex", reflex_val)
            if tier_val != "default" and tier_val in tier_groups:
                t_grp = tier_groups[tier_val]
                factor_effects["model_tier"] = (
                    sum(e["verified"] for e in t_grp) / len(t_grp)
                ) - baseline

            abs_sum = sum(abs(v) for v in factor_effects.values())
            if abs_sum > 1.0:
                factor_effects = {k: v / abs_sum for k, v in factor_effects.items()}

            wave_record: dict[str, Any] = {
                "wave_id": effective_wave_id,
                "trace_id": entry["trace_id"],
                "specialization_overlay": overlay_val,
                "decomposition_topology": topo_val,
                "tool_reflex": reflex_val,
                "model_tier": tier_val,
                "outcome": float(entry["verified"]),
                "baseline_outcome": baseline,
                "cost_usd": float(entry["cost_usd"]),
                "factor_effects": factor_effects,
            }
            if entry["has_spurious"]:
                wave_record["spurious_correlate"] = entry["spurious_correlate"]
            wave_records.append(wave_record)

        baseline_record = {
            "outcome": baseline,
            "specialization_overlay": "none",
            "decomposition_topology": "default",
            "tool_reflex": "none",
            "model_tier": "default",
        }
        causal_report = attribute_wave_cohort(
            wave_records,
            baseline_records=baseline_record,
            historical_traces=historical_traces,
            wave_id=effective_wave_id,
        )

        by_factor_lookup, reports_lookup = self._extract_causal_lookups(causal_report)

        slices_by_dim: dict[str, list[AttributionSlice]] = {
            dim: [] for dim in VALID_ATTRIBUTION_DIMENSIONS
        }
        all_slices: list[AttributionSlice] = []

        for dim in VALID_ATTRIBUTION_DIMENSIONS:
            for key, grp in grouped[dim].items():
                trace_count = len(grp)
                grp_verified_count = sum(1 for e in grp if e["is_verified_bool"])
                pass_rate = sum(e["verified"] for e in grp) / trace_count
                bailout_rate = sum(e["bailout"] for e in grp) / trace_count
                grp_mean_tokens = sum(e["tokens"] for e in grp) / trace_count
                grp_mean_wall_ms = sum(e["wall_clock_ms"] for e in grp) / trace_count
                lift_vs_baseline = pass_rate - baseline
                mast_tags = tuple(
                    sorted(
                        {
                            t
                            for e in grp
                            for t in e["mast_tags"]
                            if t and t != "none"
                        }
                    )
                )

                match = (
                    by_factor_lookup.get((dim, key))
                    or by_factor_lookup.get(("*", key))
                    or reports_lookup.get((dim, key))
                )
                if match is not None:
                    causal_shapley, explicit_dir = match
                    if explicit_dir is not None:
                        causal_direction = explicit_dir
                    elif causal_shapley > 0.01 or lift_vs_baseline > 0.05:
                        causal_direction = "win_driver"
                    elif causal_shapley < -0.01 or lift_vs_baseline < -0.05:
                        causal_direction = "regression_driver"
                    else:
                        causal_direction = "neutral"
                else:
                    causal_shapley = lift_vs_baseline
                    if causal_shapley > 0.01 or lift_vs_baseline > 0.05:
                        causal_direction = "win_driver"
                    elif causal_shapley < -0.01 or lift_vs_baseline < -0.05:
                        causal_direction = "regression_driver"
                    else:
                        causal_direction = "neutral"

                slice_obj = AttributionSlice(
                    dimension=dim,
                    key=key,
                    trace_count=trace_count,
                    verified_count=grp_verified_count,
                    pass_rate=pass_rate,
                    bailout_rate=bailout_rate,
                    mean_tokens=grp_mean_tokens,
                    mean_wall_clock_ms=grp_mean_wall_ms,
                    lift_vs_baseline=lift_vs_baseline,
                    causal_shapley=causal_shapley,
                    causal_direction=causal_direction,
                    mast_tags=mast_tags,
                )
                slices_by_dim[dim].append(slice_obj)
                all_slices.append(slice_obj)

            slices_by_dim[dim].sort(
                key=lambda s: (-abs(s.causal_shapley), -s.trace_count, s.key)
            )

        rsi_signals = self._build_rsi_signals(all_slices, baseline, sanitize_text)

        return {
            "wave_id": effective_wave_id,
            "summary": {
                "total_records": total_records,
                "verified_count": verified_count,
                "overall_pass_rate": overall_pass_rate,
                "baseline_pass_rate": baseline,
                "overall_bailout_rate": overall_bailout_rate,
                "mean_tokens": mean_tokens,
                "mean_wall_clock_ms": mean_wall_clock_ms,
                "hook_event_count": hook_event_count,
                "role_outcome_count": role_outcome_count,
            },
            "by_overlay": [s.to_dict() for s in slices_by_dim["overlay"]],
            "by_topology": [s.to_dict() for s in slices_by_dim["topology"]],
            "by_reflex": [s.to_dict() for s in slices_by_dim["reflex"]],
            "by_role": [s.to_dict() for s in slices_by_dim["role"]],
            "causal_report": causal_report,
            "rsi_signals": rsi_signals,
        }

    def export_rsi_causal_signals(
        self,
        records: Sequence[CognitiveTraceRecord | Mapping[str, Any]] | None = None,
        *,
        role_outcomes: Sequence[Mapping[str, Any]] | None = None,
        wave_id: str = "",
        baseline_pass_rate: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return prioritized /rsi-loop causal action signals for wave records."""
        report = self.attribute_wave_performance(
            records,
            role_outcomes=role_outcomes,
            wave_id=wave_id,
            baseline_pass_rate=baseline_pass_rate,
        )
        return list(report["rsi_signals"])


_PROFILE_SKIP_DIRS = frozenset({
    ".git",
    ".ops",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "target",
    "dist",
    "build",
    ".tox",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
})


def _emit_cognitive_profiler_ledger_event(
    repo_root: Path,
    *,
    stage: str,
    execution_id: str,
    detail: Mapping[str, Any],
) -> bool:
    """Emit a cognitive_profiler organ event via shared ledger helper or stdlib fallback."""
    try:
        from fractalpus.octopus_brain.ledger import emit_organ_event  # type: ignore[import-not-found]

        emit_organ_event(
            repo_root,
            capability_id="cognitive_profiler",
            stage=stage,
            execution_id=execution_id,
            detail=dict(detail),
            provenance="live",
        )
        return True
    except (ImportError, TypeError):
        pass

    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    try:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        event_id = f"evt_{os.urandom(8).hex()}"
        record: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "event_id": event_id,
            "execution_id": execution_id,
            "capability_id": "cognitive_profiler",
            "kind": "organ",
            "stage": stage,
            "state": stage,
            "provenance": "live",
            "detail": dict(detail),
            "timestamp": utc_now_iso(),
        }
        line = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(str(ledger_path), flags, 0o644)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


def _load_repo_scars(ops_dir: Path) -> list[dict[str, Any]]:
    """Load scar records from ``.ops/scars*.jsonl`` and ``.ops/scars.json``."""
    scars: list[dict[str, Any]] = []
    if not ops_dir.is_dir():
        return scars

    for path in sorted(ops_dir.glob("scars*.jsonl")):
        if not path.is_file():
            continue
        try:
            with path.open("rb") as fh:
                for line_no, raw_bytes in enumerate(fh, start=1):
                    if line_no == 1 and raw_bytes.startswith(b"\xef\xbb\xbf"):
                        raw_bytes = raw_bytes[3:]
                    text = raw_bytes.decode("utf-8", errors="ignore").strip()
                    if not text:
                        continue
                    try:
                        parsed = json.loads(text)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(parsed, dict):
                        scars.append(parsed)
        except OSError:
            continue

    scars_json = ops_dir / "scars.json"
    if scars_json.is_file():
        try:
            data = json.loads(scars_json.read_text(encoding="utf-8-sig", errors="ignore"))
            if isinstance(data, list):
                scars.extend(item for item in data if isinstance(item, dict))
            elif isinstance(data, dict):
                entries = data.get("scars") or data.get("items") or data.get("records")
                if isinstance(entries, list):
                    scars.extend(item for item in entries if isinstance(item, dict))
                elif data:
                    scars.append(data)
        except (OSError, json.JSONDecodeError):
            pass

    return scars


def _detect_stack_idioms_and_layout(root: Path) -> tuple[list[str], dict[str, Any]]:
    """Detect repository stack/build/test idioms and structural layout hints."""
    idioms: list[str] = []
    has_tests_dir = (root / "tests").is_dir() or (root / "test").is_dir()
    workflows_dir = root / ".github" / "workflows"
    has_ci = False
    if workflows_dir.is_dir():
        try:
            has_ci = any(
                p.is_file() and p.suffix.lower() in {".yml", ".yaml"}
                for p in workflows_dir.iterdir()
            )
        except OSError:
            has_ci = False

    if (root / "pyproject.toml").is_file():
        idioms.append("python:pyproject")
    if (root / "setup.py").is_file():
        idioms.append("python:setup_py")
    if (root / "setup.cfg").is_file():
        idioms.append("python:setup_cfg")
    if (root / "requirements.txt").is_file():
        idioms.append("python:requirements")
    if (root / "Cargo.toml").is_file():
        idioms.append("rust:cargo")
    if (root / "package.json").is_file():
        idioms.append("node:package_json")
    if (root / "tsconfig.json").is_file():
        idioms.append("node:tsconfig")
    if (root / "go.mod").is_file():
        idioms.append("go:mod")
    if has_tests_dir:
        idioms.append("pytest:tests_dir")
    if has_ci:
        idioms.append("ci:github_workflows")
    if (root / "AGENTS.md").is_file():
        idioms.append("docs:agents_md")
    if (root / ".ops" / "fractalpus.json").is_file():
        idioms.append("fractalpus:ops")

    # Bounded scan for *.blood files and untested Python source modules
    has_blood = False
    py_source_stems: list[str] = []
    test_stems: set[str] = set()
    max_dirs = 64
    visited_dirs = 0

    for current, dirnames, filenames in os.walk(root):
        visited_dirs += 1
        if visited_dirs > max_dirs:
            break
        dirnames[:] = sorted(
            d for d in dirnames if d not in _PROFILE_SKIP_DIRS and not d.startswith(".")
        )
        cur_path = Path(current)
        try:
            rel_parts = cur_path.relative_to(root).parts
        except ValueError:
            rel_parts = ()
        in_tests = bool(rel_parts and rel_parts[0] in {"tests", "test"})

        for fname in sorted(filenames):
            if fname.endswith(".blood"):
                has_blood = True
            elif fname.endswith(".py"):
                stem = fname[:-3]
                if in_tests or stem.startswith("test_") or stem.endswith("_test"):
                    norm = stem
                    if norm.startswith("test_"):
                        norm = norm[5:]
                    elif norm.endswith("_test"):
                        norm = norm[:-5:]
                    test_stems.add(norm)
                elif stem not in {"__init__", "__main__", "setup", "conftest"}:
                    if len(py_source_stems) < 50:
                        py_source_stems.append(stem)

    if has_blood:
        idioms.append("blood:native")

    untested_modules = sorted(
        {stem for stem in py_source_stems if stem not in test_stems}
    )

    layout = {
        "has_tests_dir": has_tests_dir,
        "has_ci": has_ci,
        "has_blood": has_blood,
        "py_source_count": len(py_source_stems),
        "untested_modules": untested_modules[:10],
    }
    return idioms, layout


def profile_repo_cognitive_state(
    repo_root: Path | str,
    *,
    execution_id: str = "",
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Profile a repository's cognitive traces, scars, failure hotspots, and blindspots.

    Reads ``<repo_root>/.ops/cognitive_traces.jsonl``, ``<repo_root>/.ops/scars*.jsonl``,
    ``<repo_root>/.ops/scars.json``, and repository layout markers to surface actionable
    stack idioms, recurring failure hotspots, and blindspots.

    When *emit_ledger* is ``True``, always emits an ``"invoked"`` organ event and emits
    an ``"effective"`` event only when profiling yields actionable data.
    """
    root = Path(repo_root).expanduser().resolve()
    ops_dir = root / ".ops"
    exec_id = execution_id.strip() if isinstance(execution_id, str) and execution_id.strip() else f"exec_{os.urandom(8).hex()}"

    # 1. Read real traces and scars
    traces_path = ops_dir / "cognitive_traces.jsonl"
    trace_events = load_mixed_trace_events(traces_path)
    trace_count = len(trace_events)

    scars = _load_repo_scars(ops_dir)
    scar_count = len(scars)

    # 2. Detect stack idioms and layout
    stack_idioms, layout = _detect_stack_idioms_and_layout(root)

    # 3. Aggregate failure hotspots from traces and scars
    sig_stats: dict[str, dict[str, Any]] = {}

    for ev in trace_events:
        record_kind = ev.get("record_kind")
        if record_kind == "cognitive_trace":
            sig = _first_non_empty_str(ev.get("trace_signature_hash"), "unknown_trace")
            guard_result = str(ev.get("guard_result") or "")
            is_fail = guard_result == "bailout" or not bool(ev.get("outcome_verified", False))
            reason = _first_non_empty_str(ev.get("bailout_reason"), guard_result)
        else:
            sig = _first_non_empty_str(
                ev.get("signature"),
                ev.get("tool_name"),
                ev.get("event_type"),
                "unknown_hook",
            )
            status = str(ev.get("status") or "").strip().lower()
            is_fail = status in _HOOK_BAILOUT_STATUSES
            reason = status

        bucket = sig_stats.setdefault(
            sig,
            {
                "signature": sig,
                "total": 0,
                "failures": 0,
                "source": "trace",
                "sample_reason": "",
            },
        )
        bucket["total"] += 1
        if is_fail:
            bucket["failures"] += 1
            if not bucket["sample_reason"] and reason:
                bucket["sample_reason"] = reason

    unresolved_scars: list[dict[str, Any]] = []
    for scar in scars:
        status = str(scar.get("status") or scar.get("state") or "open").strip().lower()
        is_resolved = status in {"resolved", "closed", "fixed", "mitigated"} or bool(scar.get("resolved"))
        if not is_resolved:
            unresolved_scars.append(scar)

        sig = _first_non_empty_str(
            scar.get("signature"),
            scar.get("pattern"),
            scar.get("id"),
            scar.get("scar_id"),
            scar.get("title"),
            "unknown_scar",
        )
        reason = _first_non_empty_str(
            scar.get("reason"),
            scar.get("summary"),
            scar.get("message"),
            status,
        )
        bucket = sig_stats.setdefault(
            sig,
            {
                "signature": sig,
                "total": 0,
                "failures": 0,
                "source": "scar",
                "sample_reason": "",
            },
        )
        bucket["total"] += 1
        bucket["failures"] += 1
        bucket["source"] = "scar" if bucket["source"] == "scar" else "trace+scar"
        if not bucket["sample_reason"] and reason:
            bucket["sample_reason"] = reason

    _severity_rank = {"high": 0, "medium": 1, "low": 2}
    failure_hotspots: list[dict[str, Any]] = []
    for bucket in sig_stats.values():
        failures = int(bucket["failures"])
        if failures <= 0:
            continue
        total = max(1, int(bucket["total"]))
        bailout_rate = round(failures / total, 4)
        if failures >= 3 or (bucket["source"] in {"scar", "trace+scar"} and failures >= 2):
            severity = "high"
        elif failures >= 2 or bailout_rate >= 0.5:
            severity = "medium"
        else:
            severity = "low"
        failure_hotspots.append(
            {
                "signature": bucket["signature"],
                "count": failures,
                "total": total,
                "bailout_rate": bailout_rate,
                "source": bucket["source"],
                "severity": severity,
                "sample_reason": bucket["sample_reason"],
            }
        )

    failure_hotspots.sort(
        key=lambda item: (
            _severity_rank.get(item["severity"], 9),
            -item["count"],
            -item["bailout_rate"],
            item["signature"],
        )
    )

    # 4. Identify repo blindspots
    blindspots: list[dict[str, Any]] = []

    if unresolved_scars:
        blindspots.append(
            {
                "kind": "unresolved_scars",
                "severity": "high" if len(unresolved_scars) >= 2 else "medium",
                "count": len(unresolved_scars),
                "summary": f"{len(unresolved_scars)} unresolved scar(s) detected in .ops/",
            }
        )

    high_failure_sigs = [
        h for h in failure_hotspots if h["severity"] == "high" or (h["count"] >= 2 and h["bailout_rate"] >= 0.5)
    ]
    for hotspot in high_failure_sigs[:10]:
        blindspots.append(
            {
                "kind": "high_failure_unguarded_signature",
                "severity": hotspot["severity"],
                "signature": hotspot["signature"],
                "count": hotspot["count"],
                "bailout_rate": hotspot["bailout_rate"],
                "summary": (
                    f"Recurring failure signature {hotspot['signature']} "
                    f"({hotspot['count']}/{hotspot['total']} failures)"
                ),
            }
        )

    has_code_or_manifest = bool(stack_idioms) or layout["py_source_count"] > 0
    if has_code_or_manifest and not layout["has_tests_dir"]:
        blindspots.append(
            {
                "kind": "missing_tests_dir",
                "severity": "medium",
                "summary": "Repository has project manifests or source files but no tests/ directory",
            }
        )

    if layout["untested_modules"] and layout["has_tests_dir"]:
        blindspots.append(
            {
                "kind": "untested_modules",
                "severity": "low",
                "modules": layout["untested_modules"],
                "count": len(layout["untested_modules"]),
                "summary": f"{len(layout['untested_modules'])} sampled Python module(s) lack matching test files",
            }
        )

    if has_code_or_manifest and not layout["has_ci"]:
        blindspots.append(
            {
                "kind": "missing_ci_config",
                "severity": "medium",
                "summary": "No GitHub Actions workflow files detected in .github/workflows/",
            }
        )

    # 5. Compute honest savings estimates and effectiveness
    effective = bool(
        blindspots
        or failure_hotspots
        or stack_idioms
        or trace_count > 0
        or scar_count > 0
    )

    if effective:
        tokens_saved_est = (
            trace_count * 120
            + scar_count * 180
            + len(failure_hotspots) * 200
            + len(blindspots) * 90
            + len(stack_idioms) * 40
        )
        ms_saved = round(
            trace_count * 15.0
            + scar_count * 25.0
            + len(failure_hotspots) * 40.0
            + len(blindspots) * 20.0
            + len(stack_idioms) * 10.0,
            2,
        )
    else:
        tokens_saved_est = 0
        ms_saved = 0.0

    # 6. Emit capability ledger events when requested
    ledger_events_emitted = 0
    if emit_ledger:
        detail: dict[str, Any] = {
            "tokens_saved_est": tokens_saved_est,
            "ms_saved": ms_saved,
            "trace_count": trace_count,
            "scar_count": scar_count,
            "hotspot_count": len(failure_hotspots),
            "blindspot_count": len(blindspots),
        }
        if _emit_cognitive_profiler_ledger_event(
            root,
            stage="invoked",
            execution_id=exec_id,
            detail=detail,
        ):
            ledger_events_emitted += 1
        if effective and _emit_cognitive_profiler_ledger_event(
            root,
            stage="effective",
            execution_id=exec_id,
            detail=detail,
        ):
            ledger_events_emitted += 1

    return {
        "organ": "cognitive_profiler",
        "execution_id": exec_id,
        "blindspots": blindspots,
        "failure_hotspots": failure_hotspots,
        "stack_idioms": stack_idioms,
        "trace_count": trace_count,
        "scar_count": scar_count,
        "tokens_saved_est": tokens_saved_est,
        "ms_saved": ms_saved,
        "effective": effective,
        "ledger_events_emitted": ledger_events_emitted,
    }
