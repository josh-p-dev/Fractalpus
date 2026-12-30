"""Live repository telemetry collector & fail-closed predicate grounding registry."""

from __future__ import annotations

import difflib
import json
import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.reopen_radar.models import TriggerCondition

_SCALAR_TYPES = (int, float, bool, str)
_TAIL_BYTES = 262_144
_KEY_SEP_RE = re.compile(r"[\s\-./]+")
_MULTI_UNDERSCORE_RE = re.compile(r"_+")


def _normalize_metric_key(raw_key: str) -> str:
    """Normalize a metric key for alias and case/hyphen-insensitive matching."""
    cleaned = _KEY_SEP_RE.sub("_", str(raw_key or "").strip().lower())
    return _MULTI_UNDERSCORE_RE.sub("_", cleaned).strip("_")


def _tokenize_metric_key(raw_key: str) -> set[str]:
    norm = _normalize_metric_key(raw_key)
    return {tok for tok in norm.split("_") if tok}


@dataclass(frozen=True)
class TelemetryMetricSpec:
    """Canonical specification for a grounded live telemetry metric key."""

    key: str
    description: str
    value_type: str
    unit: str = ""
    aliases: tuple[str, ...] = ()
    collector_source: str = "live"

    def __post_init__(self) -> None:
        canonical = str(self.key).strip()
        if not canonical:
            raise ValueError("TelemetryMetricSpec.key must be non-empty.")
        norm_aliases = tuple(
            str(a).strip() for a in self.aliases if str(a).strip() and str(a).strip() != canonical
        )
        object.__setattr__(self, "key", canonical)
        object.__setattr__(self, "aliases", norm_aliases)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "description": self.description,
            "value_type": self.value_type,
            "unit": self.unit,
            "aliases": list(self.aliases),
            "collector_source": self.collector_source,
        }


class UngroundedPredicateError(ValueError):
    """Raised fail-closed when a predicate references an unregistered metric key."""

    def __init__(
        self,
        metric_key: str,
        *,
        suggested_keys: Iterable[str] = (),
        valid_keys: Iterable[str] = (),
        ungrounded_items: Iterable[dict[str, Any]] = (),
        message: str | None = None,
    ) -> None:
        self.metric_key = str(metric_key)
        self.suggested_keys = tuple(str(k) for k in suggested_keys)
        self.valid_keys = tuple(sorted({str(k) for k in valid_keys}))
        items = tuple(dict(item) for item in ungrounded_items)
        if not items:
            items = (
                {
                    "metric_key": self.metric_key,
                    "suggested_keys": list(self.suggested_keys),
                },
            )
        self.ungrounded_items = items
        if message is None:
            hint = (
                f" Did you mean: {', '.join(self.suggested_keys)}?"
                if self.suggested_keys
                else ""
            )
            message = (
                f"Ungrounded predicate metric_key {self.metric_key!r}: "
                f"not registered in telemetry registry.{hint}"
            )
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": "UngroundedPredicateError",
            "message": str(self),
            "metric_key": self.metric_key,
            "suggested_keys": list(self.suggested_keys),
            "valid_keys_count": len(self.valid_keys),
            "ungrounded_items": [dict(item) for item in self.ungrounded_items],
        }


class TelemetryRegistry:
    """Thread-safe, dynamically extensible registry of grounded telemetry metrics."""

    def __init__(self, specs: Iterable[TelemetryMetricSpec] = ()) -> None:
        self._lock = threading.RLock()
        self._specs: dict[str, TelemetryMetricSpec] = {}
        self._normalized_index: dict[str, str] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: TelemetryMetricSpec) -> TelemetryMetricSpec:
        with self._lock:
            self._specs[spec.key] = spec
            self._normalized_index[_normalize_metric_key(spec.key)] = spec.key
            for alias in spec.aliases:
                self._normalized_index[_normalize_metric_key(alias)] = spec.key
            return spec

    def unregister(self, key: str) -> bool:
        with self._lock:
            canonical = self.resolve_key(key)
            if canonical is None or canonical not in self._specs:
                return False
            spec = self._specs.pop(canonical)
            self._normalized_index.pop(_normalize_metric_key(spec.key), None)
            for alias in spec.aliases:
                norm_alias = _normalize_metric_key(alias)
                if self._normalized_index.get(norm_alias) == canonical:
                    self._normalized_index.pop(norm_alias, None)
            return True

    def resolve_key(self, raw_key: str) -> str | None:
        key_str = str(raw_key or "").strip()
        if not key_str:
            return None
        with self._lock:
            if key_str in self._specs:
                return key_str
            return self._normalized_index.get(_normalize_metric_key(key_str))

    def is_registered(self, raw_key: str) -> bool:
        return self.resolve_key(raw_key) is not None

    def get(self, raw_key: str) -> TelemetryMetricSpec | None:
        with self._lock:
            canonical = self.resolve_key(raw_key)
            return self._specs.get(canonical) if canonical is not None else None

    def canonical_keys(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._specs))

    def all_specs(self) -> tuple[TelemetryMetricSpec, ...]:
        with self._lock:
            return tuple(self._specs[k] for k in sorted(self._specs))

    def suggest_keys(
        self,
        metric_key: str,
        *,
        limit: int = 5,
        extra_valid_keys: Iterable[str] = (),
    ) -> list[str]:
        if limit <= 0:
            return []
        norm_query = _normalize_metric_key(metric_key)
        query_tokens = _tokenize_metric_key(metric_key)
        with self._lock:
            norm_to_canonical: dict[str, str] = dict(self._normalized_index)
            for key in self._specs:
                norm_to_canonical.setdefault(_normalize_metric_key(key), key)
        for extra in extra_valid_keys:
            extra_str = str(extra).strip()
            if extra_str:
                norm_to_canonical.setdefault(_normalize_metric_key(extra_str), extra_str)

        if not norm_query or not norm_to_canonical:
            return []

        scored: dict[str, float] = {}
        close = difflib.get_close_matches(
            norm_query, list(norm_to_canonical.keys()), n=max(limit * 3, 10), cutoff=0.4
        )
        for idx, match_norm in enumerate(close):
            canonical = norm_to_canonical[match_norm]
            ratio = difflib.SequenceMatcher(None, norm_query, match_norm).ratio()
            score = ratio + (0.05 / (idx + 1))
            if score > scored.get(canonical, 0.0):
                scored[canonical] = score

        if query_tokens:
            for norm_cand, canonical in norm_to_canonical.items():
                cand_tokens = _tokenize_metric_key(norm_cand)
                overlap = len(query_tokens & cand_tokens)
                if overlap > 0:
                    jaccard = overlap / float(len(query_tokens | cand_tokens))
                    token_score = 0.35 + 0.55 * jaccard
                    if token_score > scored.get(canonical, 0.0):
                        scored[canonical] = token_score

        ranked = sorted(scored.items(), key=lambda pair: (-pair[1], pair[0]))
        return [key for key, _ in ranked[:limit]]

    def validate_metric_key(
        self,
        metric_key: str,
        *,
        extra_valid_keys: Iterable[str] = (),
    ) -> str:
        resolved = self.resolve_key(metric_key)
        if resolved is not None:
            return resolved
        extras_list = [str(k).strip() for k in extra_valid_keys if str(k).strip()]
        extra_by_norm = {_normalize_metric_key(k): k for k in extras_list}
        norm = _normalize_metric_key(metric_key)
        if norm in extra_by_norm:
            return extra_by_norm[norm]
        valid = tuple(sorted(set(self.canonical_keys()) | set(extras_list)))
        suggestions = self.suggest_keys(metric_key, limit=5, extra_valid_keys=extras_list)
        raise UngroundedPredicateError(
            metric_key,
            suggested_keys=suggestions,
            valid_keys=valid,
        )

    def to_dict(self) -> dict[str, Any]:
        specs = self.all_specs()
        return {
            "count": len(specs),
            "canonical_keys": [s.key for s in specs],
            "specs": [s.to_dict() for s in specs],
        }


_DEFAULT_METRIC_SPECS: tuple[TelemetryMetricSpec, ...] = (
    TelemetryMetricSpec(
        key="clean_micro_releases",
        description="Count of clean micro-releases recorded with zero rollbacks.",
        value_type="int",
        unit="releases",
        aliases=("clean_releases", "micro_releases_clean"),
        collector_source="live_release_history",
    ),
    TelemetryMetricSpec(
        key="blood_podcast_cli_us",
        description="Measured Blood podcast CLI latency in microseconds.",
        value_type="float",
        unit="us",
        aliases=("blood_podcast_latency_us", "podcast_cli_us"),
        collector_source="live_rsi_benchmark",
    ),
    TelemetryMetricSpec(
        key="open_issues_count",
        description="Count of open tracked issues from local board/sync telemetry.",
        value_type="int",
        unit="issues",
        aliases=("open_issues", "gh_open_issues"),
        collector_source="live_board_cache",
    ),
    TelemetryMetricSpec(
        key="wired_live_organs",
        description="Count of wired live Fractalpus organs detected in repository.",
        value_type="int",
        unit="organs",
        aliases=("live_organs_count", "wired_organs"),
        collector_source="live_repo_structure",
    ),
    TelemetryMetricSpec(
        key="pytest_pass_rate",
        description="Observed pytest suite pass rate in [0.0, 1.0].",
        value_type="float",
        unit="ratio",
        aliases=("test_pass_rate",),
        collector_source="live_rsi_telemetry",
    ),
    TelemetryMetricSpec(
        key="capability_ledger_records",
        description="Count of recent records in .ops/capability_ledger.jsonl.",
        value_type="int",
        unit="records",
        aliases=("capability_records",),
        collector_source="capability_ledger",
    ),
    TelemetryMetricSpec(
        key="reopen_radar_dormant_count",
        description="Count of dormant hypotheses in .ops/reopen_radar.jsonl.",
        value_type="int",
        unit="hypotheses",
        aliases=("dormant_hypotheses_count",),
        collector_source="reopen_radar_store",
    ),
    TelemetryMetricSpec(
        key="reopen_radar_reopened_count",
        description="Count of reopened hypotheses in .ops/reopen_radar.jsonl.",
        value_type="int",
        unit="hypotheses",
        aliases=("reopened_hypotheses_count",),
        collector_source="reopen_radar_store",
    ),
    TelemetryMetricSpec(
        key="graveyard_entries_count",
        description="Count of entries recorded in .ops/graveyard.jsonl.",
        value_type="int",
        unit="entries",
        aliases=("graveyard_count",),
        collector_source="graveyard_jsonl",
    ),
    TelemetryMetricSpec(
        key="active_smartscripts_count",
        description="Count of active SmartScript manifests discovered in repository.",
        value_type="int",
        unit="scripts",
        aliases=("smartscripts_count",),
        collector_source="live_smartscripts",
    ),
    TelemetryMetricSpec(
        key="rsi_events_count",
        description="Count of RSI telemetry events found under .ops/rsi/.",
        value_type="int",
        unit="events",
        aliases=("rsi_records_count",),
        collector_source="rsi_telemetry",
    ),
    TelemetryMetricSpec(
        key="cli_commands_count",
        description="Count of cellular CLI command modules under fractalpus/commands/.",
        value_type="int",
        unit="commands",
        aliases=("cellular_cli_commands_count",),
        collector_source="live_cli_commands",
    ),
    TelemetryMetricSpec(
        key="substrate_manifest_models",
        description="Count of substrate models declared in substrate manifest or config.",
        value_type="int",
        unit="models",
        aliases=("substrate_models_count",),
        collector_source="substrate_manifest",
    ),
    TelemetryMetricSpec(
        key="capability_available_count",
        description="Count of available capability ledger records.",
        value_type="int",
        collector_source="capability_ledger",
    ),
    TelemetryMetricSpec(
        key="capability_enabled_count",
        description="Count of enabled capability ledger records.",
        value_type="int",
        collector_source="capability_ledger",
    ),
    TelemetryMetricSpec(
        key="capability_invoked_count",
        description="Count of invoked capability ledger records.",
        value_type="int",
        collector_source="capability_ledger",
    ),
    TelemetryMetricSpec(
        key="capability_effective_count",
        description="Count of effective capability ledger records.",
        value_type="int",
        collector_source="capability_ledger",
    ),
    TelemetryMetricSpec(
        key="jev_receipt_count",
        description="Count of recent records in .ops/jev_receipts.jsonl.",
        value_type="int",
        collector_source="jev_receipts",
    ),
    TelemetryMetricSpec(
        key="native_crate_present",
        description="Whether fractalpus-native/Cargo.toml exists in the repository.",
        value_type="bool",
        collector_source="config_telemetry",
    ),
    TelemetryMetricSpec(
        key="native_crate_live",
        description="Whether the native Rust/Blood crate is active.",
        value_type="bool",
        collector_source="config_telemetry",
    ),
    TelemetryMetricSpec(
        key="peer_sniper_enabled",
        description="Whether cross-harness peer sniper is enabled in config.",
        value_type="bool",
        collector_source="config_telemetry",
    ),
    TelemetryMetricSpec(
        key="context_window",
        description="Configured model context window in tokens.",
        value_type="int",
        unit="tokens",
        collector_source="config_telemetry",
    ),
    TelemetryMetricSpec(
        key="hook_latency_ms",
        description="Measured hook execution latency in milliseconds.",
        value_type="float",
        unit="ms",
        aliases=("blood_hook_latency_ms",),
        collector_source="capability_ledger",
    ),
    TelemetryMetricSpec(
        key="latency_ms",
        description="Measured generic operation latency in milliseconds.",
        value_type="float",
        unit="ms",
        collector_source="capability_ledger",
    ),
    TelemetryMetricSpec(
        key="jev_latency_ms",
        description="Measured Jev System-1 call latency in milliseconds.",
        value_type="float",
        unit="ms",
        collector_source="jev_receipts",
    ),
    TelemetryMetricSpec(
        key="inference_cost_per_1m",
        description="Measured inference cost per 1M tokens in USD.",
        value_type="float",
        unit="usd",
        aliases=("openrouter_floor_cost_per_1m",),
        collector_source="jev_receipts",
    ),
    TelemetryMetricSpec(
        key="cost_per_1m",
        description="Measured cost per 1M tokens in USD.",
        value_type="float",
        unit="usd",
        collector_source="jev_receipts",
    ),
    TelemetryMetricSpec(
        key="cost_usd",
        description="Measured call cost in USD.",
        value_type="float",
        unit="usd",
        collector_source="jev_receipts",
    ),
    TelemetryMetricSpec(
        key="throughput_delta",
        description="Observed wave throughput delta.",
        value_type="float",
        collector_source="wave_telemetry",
    ),
    TelemetryMetricSpec(
        key="throughput_delta_pct",
        description="Observed wave throughput delta percentage.",
        value_type="float",
        unit="pct",
        collector_source="wave_telemetry",
    ),
    TelemetryMetricSpec(
        key="manual_reopen",
        description="Manual operator reopen trigger marker.",
        value_type="bool",
        collector_source="manual",
    ),
)

DEFAULT_TELEMETRY_REGISTRY = TelemetryRegistry(_DEFAULT_METRIC_SPECS)


def register_telemetry_metric(spec: TelemetryMetricSpec) -> TelemetryMetricSpec:
    """Register a telemetry metric spec on ``DEFAULT_TELEMETRY_REGISTRY``."""
    return DEFAULT_TELEMETRY_REGISTRY.register(spec)


def list_registered_telemetry_keys(
    *,
    registry: TelemetryRegistry | None = None,
) -> tuple[str, ...]:
    """Return sorted canonical telemetry keys from ``registry`` (or default)."""
    reg = registry or DEFAULT_TELEMETRY_REGISTRY
    return reg.canonical_keys()


def suggest_telemetry_keys(
    metric_key: str,
    *,
    limit: int = 5,
    registry: TelemetryRegistry | None = None,
    extra_valid_keys: Iterable[str] = (),
) -> list[str]:
    """Return close canonical telemetry key suggestions for ``metric_key``."""
    reg = registry or DEFAULT_TELEMETRY_REGISTRY
    return reg.suggest_keys(metric_key, limit=limit, extra_valid_keys=extra_valid_keys)


def _extract_condition_metric_key(cond: Any) -> str:
    if isinstance(cond, TriggerCondition):
        return cond.metric_key
    if isinstance(cond, Mapping):
        return str(cond.get("metric_key", "")).strip()
    if isinstance(cond, str):
        return cond.strip()
    raise TypeError(f"Unsupported predicate condition type: {type(cond).__name__}")


def validate_predicate_grounding(
    conditions: Iterable[TriggerCondition | Mapping[str, Any] | str],
    *,
    registry: TelemetryRegistry | None = None,
    extra_valid_keys: Iterable[str] = (),
) -> dict[str, Any]:
    """Validate whether all condition metric keys are grounded in ``registry``."""
    reg = registry or DEFAULT_TELEMETRY_REGISTRY
    extras = tuple(str(k).strip() for k in extra_valid_keys if str(k).strip())
    resolved_keys: dict[str, str] = {}
    ungrounded: list[dict[str, Any]] = []
    total = 0

    for idx, cond in enumerate(conditions):
        total += 1
        raw_key = _extract_condition_metric_key(cond)
        try:
            canonical = reg.validate_metric_key(raw_key, extra_valid_keys=extras)
            resolved_keys[raw_key] = canonical
        except UngroundedPredicateError as exc:
            ungrounded.append(
                {
                    "index": idx,
                    "metric_key": raw_key,
                    "suggested_keys": list(exc.suggested_keys),
                }
            )

    return {
        "grounded": len(ungrounded) == 0,
        "total_conditions": total,
        "grounded_count": total - len(ungrounded),
        "ungrounded_count": len(ungrounded),
        "resolved_keys": resolved_keys,
        "ungrounded": ungrounded,
    }


def assert_predicates_grounded(
    conditions: Iterable[TriggerCondition | Mapping[str, Any] | str],
    *,
    registry: TelemetryRegistry | None = None,
    extra_valid_keys: Iterable[str] = (),
) -> dict[str, str]:
    """Fail-closed assertion that every condition references a grounded metric key."""
    reg = registry or DEFAULT_TELEMETRY_REGISTRY
    extras = tuple(str(k).strip() for k in extra_valid_keys if str(k).strip())
    report = validate_predicate_grounding(
        conditions,
        registry=reg,
        extra_valid_keys=extras,
    )
    if not report["grounded"]:
        first = report["ungrounded"][0]
        valid_keys = tuple(sorted(set(reg.canonical_keys()) | set(extras)))
        raise UngroundedPredicateError(
            first["metric_key"],
            suggested_keys=first["suggested_keys"],
            valid_keys=valid_keys,
            ungrounded_items=report["ungrounded"],
        )
    return dict(report["resolved_keys"])


def bind_s2_predicates(
    conditions: Iterable[TriggerCondition | Mapping[str, Any]],
    *,
    registry: TelemetryRegistry | None = None,
    extra_valid_keys: Iterable[str] = (),
) -> list[TriggerCondition]:
    """Normalize aliases to canonical keys and fail closed on any phantom metric key."""
    cond_list = list(conditions)
    resolved = assert_predicates_grounded(
        cond_list,
        registry=registry,
        extra_valid_keys=extra_valid_keys,
    )
    bound: list[TriggerCondition] = []
    for cond in cond_list:
        if isinstance(cond, TriggerCondition):
            canonical_key = resolved[cond.metric_key]
            bound.append(
                TriggerCondition(
                    metric_key=canonical_key,
                    operator=cond.operator,
                    threshold=cond.threshold,
                    unit=cond.unit,
                    description=cond.description,
                )
            )
        elif isinstance(cond, Mapping):
            raw_key = str(cond.get("metric_key", "")).strip()
            canonical_key = resolved[raw_key]
            bound.append(
                TriggerCondition(
                    metric_key=canonical_key,
                    operator=str(cond["operator"]),
                    threshold=cond["threshold"],
                    unit=str(cond.get("unit", "")),
                    description=str(cond.get("description", "")),
                )
            )
        else:
            raise TypeError(f"Unsupported predicate condition type: {type(cond).__name__}")
    return bound


def _is_scalar(value: Any) -> bool:
    return isinstance(value, _SCALAR_TYPES)


def _extract_dict_metrics(data: dict[str, Any], metrics: dict[str, Any]) -> None:
    """Extract scalar metrics from a flat or ``metrics``-nested dict."""
    for key, val in data.items():
        if key == "metrics" and isinstance(val, dict):
            for mk, mv in val.items():
                if _is_scalar(mv):
                    metrics[str(mk)] = mv
        elif _is_scalar(val) and not key.startswith("_"):
            metrics[str(key)] = val


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return records
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                records.append(obj)
        except json.JSONDecodeError:
            continue
    return records


def _read_jsonl_tail_records(path: Path, max_bytes: int = _TAIL_BYTES) -> list[dict[str, Any]]:
    """Read JSONL dict records from the last ``max_bytes`` of ``path``."""
    records: list[dict[str, Any]] = []
    try:
        file_size = path.stat().st_size
        if file_size <= 0:
            return records
        offset = max(0, file_size - max_bytes)
        with path.open("rb") as fh:
            if offset > 0:
                fh.seek(offset)
            chunk = fh.read()
    except OSError:
        return records
    if offset > 0:
        newline_idx = chunk.find(b"\n")
        if newline_idx == -1:
            return records
        chunk = chunk[newline_idx + 1 :]
    text = chunk.decode("utf-8", errors="replace")
    text = text.removeprefix("\ufeff")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                records.append(obj)
        except json.JSONDecodeError:
            continue
    return records


def _count_nonempty_lines(path: Path) -> int:
    try:
        count = 0
        with path.open("rb") as fh:
            for line in fh:
                if line.strip():
                    count += 1
        return count
    except OSError:
        return 0


def _collect_rsi_telemetry(repo_root: Path, metrics: dict[str, Any], sources: list[str]) -> None:
    rsi_dir = repo_root / ".ops" / "rsi"
    if not rsi_dir.is_dir():
        return
    rsi_events = 0
    for path in sorted(rsi_dir.iterdir()):
        if not path.is_file():
            continue
        if path.suffix == ".json":
            data = _read_json(path)
            if data is not None:
                _extract_dict_metrics(data, metrics)
                rsi_events += 1
                sources.append(str(path.relative_to(repo_root)).replace("\\", "/"))
        elif path.suffix == ".jsonl":
            records = _read_jsonl_records(path)
            if records:
                for rec in records:
                    _extract_dict_metrics(rec, metrics)
                rsi_events += len(records)
                sources.append(str(path.relative_to(repo_root)).replace("\\", "/"))
    metrics.setdefault("rsi_events_count", rsi_events)


def _collect_capability_ledger(
    repo_root: Path, metrics: dict[str, Any], sources: list[str]
) -> None:
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    if not ledger_path.is_file():
        return
    records = _read_jsonl_tail_records(ledger_path)
    if not records:
        return
    sources.append(".ops/capability_ledger.jsonl")
    metrics["capability_ledger_records"] = len(records)
    available = 0
    enabled = 0
    invoked = 0
    effective = 0
    for rec in records:
        if rec.get("available"):
            available += 1
        if rec.get("enabled"):
            enabled += 1
        if rec.get("invoked"):
            invoked += 1
        if rec.get("effective"):
            effective += 1
        if isinstance(rec.get("metrics"), dict):
            _extract_dict_metrics({"metrics": rec["metrics"]}, metrics)
        for direct_key in (
            "hook_latency_ms",
            "latency_ms",
            "inference_cost_per_1m",
            "cost_per_1m",
            "context_window",
            "native_crate_live",
        ):
            if direct_key in rec and _is_scalar(rec[direct_key]):
                metrics[direct_key] = rec[direct_key]
    metrics.setdefault("capability_available_count", available)
    metrics.setdefault("capability_enabled_count", enabled)
    metrics.setdefault("capability_invoked_count", invoked)
    metrics.setdefault("capability_effective_count", effective)


def _collect_jev_receipts(
    repo_root: Path, metrics: dict[str, Any], sources: list[str]
) -> None:
    jev_path = repo_root / ".ops" / "jev_receipts.jsonl"
    if not jev_path.is_file():
        return
    records = _read_jsonl_tail_records(jev_path)
    if not records:
        return
    sources.append(".ops/jev_receipts.jsonl")
    metrics["jev_receipt_count"] = len(records)
    for rec in records:
        if isinstance(rec.get("metrics"), dict):
            _extract_dict_metrics({"metrics": rec["metrics"]}, metrics)
        for key in (
            "inference_cost_per_1m",
            "cost_per_1m",
            "cost_usd",
            "latency_ms",
            "jev_latency_ms",
            "hook_latency_ms",
        ):
            if key in rec and _is_scalar(rec[key]):
                metrics[key] = rec[key]


def _collect_config_telemetry(
    repo_root: Path, metrics: dict[str, Any], sources: list[str]
) -> None:
    native_cargo = repo_root / "fractalpus-native" / "Cargo.toml"
    metrics.setdefault("native_crate_present", native_cargo.is_file())
    if native_cargo.is_file():
        metrics.setdefault("native_crate_live", False)

    for rel in ("fractalpus.config.json", ".ops/fractalpus.json"):
        cfg_path = repo_root / rel
        if not cfg_path.is_file():
            continue
        data = _read_json(cfg_path)
        if data is None:
            continue
        sources.append(rel)
        if isinstance(data.get("metrics"), dict):
            _extract_dict_metrics({"metrics": data["metrics"]}, metrics)
        models = data.get("models")
        if isinstance(models, dict):
            if "peer_sniper_enabled" in models and isinstance(models["peer_sniper_enabled"], bool):
                metrics["peer_sniper_enabled"] = models["peer_sniper_enabled"]
            if "context_window" in models and _is_scalar(models["context_window"]):
                metrics["context_window"] = models["context_window"]
            model_entries = sum(
                1 for k, v in models.items() if isinstance(v, str) and not k.startswith("_")
            )
            if model_entries > 0:
                metrics.setdefault("substrate_manifest_models", model_entries)
        if "context_window" in data and _is_scalar(data["context_window"]):
            metrics["context_window"] = data["context_window"]
        if "native_crate_live" in data and isinstance(data["native_crate_live"], bool):
            metrics["native_crate_live"] = data["native_crate_live"]


def _collect_canonical_live_signals(
    repo_root: Path, metrics: dict[str, Any], sources: list[str]
) -> None:
    """Fast-collect canonical local signals (< 50ms, zero subprocess/network, no .worktrees)."""
    ops_dir = repo_root / ".ops"

    graveyard_path = ops_dir / "graveyard.jsonl"
    if graveyard_path.is_file():
        metrics.setdefault("graveyard_entries_count", _count_nonempty_lines(graveyard_path))
        sources.append(".ops/graveyard.jsonl")

    radar_path = ops_dir / "reopen_radar.jsonl"
    if radar_path.is_file():
        dormant = 0
        reopened = 0
        seen: dict[str, str] = {}
        for rec in _read_jsonl_records(radar_path):
            payload = rec.get("record") if rec.get("event") == "hypothesis" else rec
            if not isinstance(payload, dict):
                continue
            hid = payload.get("hypothesis_id") or payload.get("decision_id")
            if not hid:
                continue
            seen[str(hid)] = str(payload.get("status", "dormant"))
        for st in seen.values():
            if st == "dormant":
                dormant += 1
            elif st == "reopened_for_trial":
                reopened += 1
        metrics.setdefault("reopen_radar_dormant_count", dormant)
        metrics.setdefault("reopen_radar_reopened_count", reopened)
        sources.append(".ops/reopen_radar.jsonl")

    commands_dir = repo_root / "fractalpus" / "commands"
    if commands_dir.is_dir():
        try:
            cmd_count = sum(
                1
                for entry in commands_dir.iterdir()
                if entry.is_file()
                and entry.name.endswith("_cmd.py")
                and not entry.name.startswith("_")
            )
        except OSError:
            cmd_count = 0
        metrics.setdefault("cli_commands_count", cmd_count)
        sources.append("fractalpus/commands")

    probes_dir = repo_root / "fractalpus" / "organ_probes"
    if probes_dir.is_dir():
        try:
            organ_count = sum(
                1
                for entry in probes_dir.iterdir()
                if entry.is_file()
                and entry.suffix == ".py"
                and not entry.name.startswith("_")
            )
        except OSError:
            organ_count = 0
        metrics.setdefault("wired_live_organs", organ_count)
        sources.append("fractalpus/organ_probes")

    smartscripts_count = 0
    for ss_dir in (ops_dir / "smartscripts", repo_root / "smartscripts"):
        if ss_dir.is_dir():
            try:
                smartscripts_count += sum(
                    1 for entry in ss_dir.iterdir() if entry.is_file() and entry.suffix == ".json"
                )
            except OSError:
                continue
    if smartscripts_count > 0 or (ops_dir / "smartscripts").is_dir():
        metrics.setdefault("active_smartscripts_count", smartscripts_count)

    for rel_release in (
        ".ops/release_train_state.json",
        ".ops/release_train_subsystem_state.json",
        ".ops/releases.jsonl",
    ):
        rel_path = repo_root / rel_release
        if not rel_path.is_file():
            continue
        if rel_path.suffix == ".json":
            data = _read_json(rel_path)
            if data and isinstance(data.get("clean_micro_releases"), int) and not isinstance(
                data.get("clean_micro_releases"), bool
            ):
                metrics.setdefault("clean_micro_releases", data["clean_micro_releases"])
                sources.append(rel_release)
        elif rel_path.suffix == ".jsonl":
            recs = _read_jsonl_records(rel_path)
            clean_count = sum(1 for r in recs if not r.get("rolled_back"))
            metrics.setdefault("clean_micro_releases", clean_count)
            sources.append(rel_release)

    if "clean_micro_releases" not in metrics:
        rt_dir = ops_dir / "release_train"
        if rt_dir.is_dir():
            executed_clean = 0
            for entry in sorted(rt_dir.glob("release_train_*.json")):
                rec = _read_json(entry)
                if rec and rec.get("executed") is True and not rec.get("rolled_back"):
                    executed_clean += 1
            if executed_clean > 0:
                metrics["clean_micro_releases"] = executed_clean
                sources.append(".ops/release_train")

    if "clean_micro_releases" not in metrics and (repo_root / ".git").exists():
        import subprocess

        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "tag", "-l", "v*"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3.0,
                check=False,
            )
            if proc.returncode == 0:
                tags = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
                if tags:
                    metrics["clean_micro_releases"] = len(tags)
                    sources.append("git:tags:v*")
        except (OSError, subprocess.SubprocessError):
            pass

    if "blood_podcast_cli_us" not in metrics:
        bench_candidates = [
            ops_dir / "blood_podcast_cli_bench.json",
            ops_dir / "benchmarks" / "blood_podcast_cli.json",
            ops_dir / "rsi" / "blood_podcast_cli_bench.json",
        ]
        for bench_path in bench_candidates:
            if not bench_path.is_file():
                continue
            bdata = _read_json(bench_path)
            if not bdata:
                continue
            for key in ("blood_podcast_cli_us", "blood_podcast_latency_us", "podcast_cli_us", "median_us", "p50_us"):
                val = bdata.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    metrics["blood_podcast_cli_us"] = float(val)
                    sources.append(str(bench_path.relative_to(repo_root)).replace("\\", "/"))
                    break
            if "blood_podcast_cli_us" in metrics:
                break

    board_cache = ops_dir / "board_state.json"
    if board_cache.is_file():
        board_data = _read_json(board_cache)
        if board_data and isinstance(board_data.get("open_issues_count"), int):
            metrics.setdefault("open_issues_count", board_data["open_issues_count"])
            sources.append(".ops/board_state.json")


def collect_telemetry_snapshot(
    repo_root: Path,
    overrides: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Collect a read-only telemetry snapshot from live repo signals.

    Sources scanned (missing/malformed files are silently skipped):
    - ``.ops/rsi/*.json`` and ``.ops/rsi/*.jsonl``
    - ``.ops/capability_ledger.jsonl``
    - ``.ops/jev_receipts.jsonl``
    - ``fractalpus.config.json`` and ``.ops/fractalpus.json``
    - Fast local repo counts (commands, organs, graveyard, reopen_radar, smartscripts)
    - Caller-provided ``overrides`` (applied last).
    """
    root = Path(repo_root).resolve()
    metrics: dict[str, Any] = {}
    sources: list[str] = []

    _collect_config_telemetry(root, metrics, sources)
    _collect_rsi_telemetry(root, metrics, sources)
    _collect_capability_ledger(root, metrics, sources)
    _collect_jev_receipts(root, metrics, sources)
    _collect_canonical_live_signals(root, metrics, sources)

    try:
        from fractalpus.smartscripts.substrate_manifest import (
            build_substrate_manifest,
            extract_flat_metrics,
        )

        manifest = build_substrate_manifest(root)
        flat = extract_flat_metrics(manifest)
        if isinstance(flat, dict):
            for key, value in flat.items():
                if value is not None and _is_scalar(value):
                    metrics.setdefault(str(key), value)
            if isinstance(manifest, dict) and isinstance(manifest.get("models"), (dict, list)):
                metrics.setdefault("substrate_manifest_models", len(manifest["models"]))
            sources.append("substrate_manifest_v1")
    except ImportError:
        pass

    if overrides:
        for key, value in overrides.items():
            metrics[str(key)] = value
        sources.append("caller_overrides")

    return metrics, tuple(sorted(set(sources)))


__all__ = [
    "DEFAULT_TELEMETRY_REGISTRY",
    "TelemetryMetricSpec",
    "TelemetryRegistry",
    "UngroundedPredicateError",
    "assert_predicates_grounded",
    "bind_s2_predicates",
    "collect_telemetry_snapshot",
    "list_registered_telemetry_keys",
    "register_telemetry_metric",
    "suggest_telemetry_keys",
    "validate_predicate_grounding",
]
