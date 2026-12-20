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
DEFAULT_LEDGER_RELPATH = Path(".ops") / "cognitive_traces.jsonl"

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

    def to_dict(self) -> dict[str, Any]:
        """Convert to a JSON-serializable dictionary."""
        return {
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
        )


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
    records: Sequence[CognitiveTraceRecord],
) -> dict[str, SignatureSummary]:
    """Group *records* by trace_signature_hash and compute SignatureSummary values."""
    grouped: dict[str, list[CognitiveTraceRecord]] = defaultdict(list)
    for rec in records:
        grouped[rec.trace_signature_hash].append(rec)

    summaries: dict[str, SignatureSummary] = {}
    for sig, recs in grouped.items():
        total_count = len(recs)
        verified_count = sum(
            1 for r in recs if r.outcome_verified and r.guard_result != "bailout"
        )
        pass_rate = verified_count / total_count if total_count > 0 else 0.0
        unique_branch_variants = len({r.read_set_keys for r in recs})
        max_residual_llm_slots = max(
            r.binding_classification.residual_llm_slots for r in recs
        )
        latest = recs[-1]
        latest_residual_llm_slots = latest.binding_classification.residual_llm_slots

        t2_recs = [r for r in recs if r.tier == "T2"]
        tier2_call_count = len(t2_recs)
        if tier2_call_count > 0:
            window = t2_recs[-DEMOTION_WINDOW_SIZE:]
            bailouts = sum(1 for r in window if r.guard_result == "bailout")
            rolling_20_bailout_rate = bailouts / len(window)
        else:
            rolling_20_bailout_rate = 0.0

        total_tokens_in = sum(r.tokens_in for r in recs)
        total_tokens_out = sum(r.tokens_out for r in recs)
        mean_wall_clock_ms = sum(r.wall_clock_ms for r in recs) / total_count
        latest_tier = latest.tier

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
