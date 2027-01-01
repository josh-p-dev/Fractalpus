"""Live Autonomous Multi-Repo Fleet Throughput & S2 `:floor` / S1 `jev-1.16.0` Economic Compounding Dashboard.

Pure Python 3.10+ stdlib + package-qualified ``fractalpus.*`` imports only (wheel-safe).
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.economics.adaptive_backpressure_telemetry import (
    BackpressureSample,
    BackpressureTracker,
)

try:
    from fractalpus.config_loader import load_config
except ImportError:  # pragma: no cover - optional fallback for minimal installs
    load_config = None  # type: ignore[assignment]


_NON_LIVE_TOKENS = frozenset({
    "synthetic",
    "dry_run",
    "dry-run",
    "unit_test",
    "unit-test",
    "unit_verified",
    "mock",
    "mocked",
    "fake",
    "stub",
    "fixture",
    "simulated",
    "simulation",
    "test",
})

# Hard Privacy Rail compiled patterns
_RE_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*")
_RE_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
_RE_API_KEYS = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{12,}|or-[A-Za-z0-9_\-]{12,}|ghp_[A-Za-z0-9]{16,}"
    r"|gho_[A-Za-z0-9]{16,}|xoxb-[A-Za-z0-9\-]{12,}|AIza[A-Za-z0-9_\-]{20,})\b"
)
_RE_KV_SECRET = re.compile(
    r"(?i)\b(api_key|api-key|apikey|token|access_token|auth_token|secret|password|passwd|cookie)"
    r"(\s*[:=]\s*)(['\"]?)([^\s'\",;}]+)\3"
)
_RE_DATA_URI = re.compile(
    r"(?i)data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]+"
)
_RE_WIN_HOME = re.compile(r"(?i)[A-Z]:\\Users\\[^\\/:*?\"<>|\r\n]+(?:\\[^\s'\",;)]*)?")
_RE_MAC_HOME = re.compile(r"/Users/[^/\s'\",;)]+(?:/[^\s'\",;)]*)?")
_RE_LINUX_HOME = re.compile(r"/home/[^/\s'\",;)]+(?:/[^\s'\",;)]*)?")


def redact_text(text: str) -> str:
    """Apply the Hard Privacy Rail to strip secrets, tokens, data URIs, and local home paths."""
    if not text:
        return text
    out = _RE_DATA_URI.sub("[REDACTED_DATA_URI]", text)
    out = _RE_BEARER.sub("Bearer [REDACTED_TOKEN]", out)
    out = _RE_JWT.sub("[REDACTED_JWT]", out)
    out = _RE_API_KEYS.sub("[REDACTED_KEY]", out)
    out = _RE_KV_SECRET.sub(r"\1\2\3[REDACTED]\3", out)
    out = _RE_WIN_HOME.sub("[REDACTED_PATH]", out)
    out = _RE_MAC_HOME.sub("[REDACTED_PATH]", out)
    out = _RE_LINUX_HOME.sub("[REDACTED_PATH]", out)
    return out


def sanitize_repo_label(repo_path: str | Path) -> str:
    """Return a sanitized repository basename without leaking local usernames or home paths."""
    raw = str(repo_path).strip()
    if not raw:
        return "unknown-repo"
    normalized = raw.replace("\\", "/").rstrip("/")
    if re.fullmatch(r"(?i)(?:[A-Z]:)?/(?:Users|home)/[^/]+", normalized):
        return "redacted-repo"
    if re.fullmatch(r"(?i)[A-Z]:/Users/[^/]+", normalized):
        return "redacted-repo"
    base = normalized.rsplit("/", 1)[-1] if "/" in normalized else normalized
    cleaned = redact_text(base).strip()
    if not cleaned or cleaned in {"[REDACTED_PATH]", ".", ".."}:
        return "redacted-repo"
    return cleaned


def sanitize_payload(obj: Any) -> Any:
    """Recursively redact strings, dict keys, and values in nested payloads."""
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, Mapping):
        return {
            redact_text(str(k)): sanitize_payload(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [sanitize_payload(item) for item in obj]
    if isinstance(obj, tuple):
        return [sanitize_payload(item) for item in obj]
    if isinstance(obj, Path):
        return sanitize_repo_label(obj)
    return obj


def resolve_tier_models(repo_root: Path | None = None) -> dict[str, str]:
    """Resolve S1 hosted Jev model and S2 `:floor` model from config with ledger fallbacks."""
    default_s1 = HOSTED_JEV_MODEL_ID
    default_s2 = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"

    s1_model = default_s1
    s2_model = default_s2

    if load_config is not None:
        cfg: Mapping[str, Any] | None = None
        try:
            loaded = load_config(repo_root) if repo_root is not None else load_config()
            if isinstance(loaded, Mapping):
                cfg = loaded
        except TypeError:
            try:
                loaded = load_config()
                if isinstance(loaded, Mapping):
                    cfg = loaded
            except (OSError, ValueError, RuntimeError):
                cfg = None
        except (OSError, ValueError, RuntimeError):
            cfg = None

        if cfg is not None:
            jev_cfg = cfg.get("jev")
            if isinstance(jev_cfg, Mapping):
                candidate = jev_cfg.get("model") or jev_cfg.get("model_id")
                if isinstance(candidate, str) and candidate.strip():
                    s1_model = candidate.strip()

            s2_cfg = cfg.get("s2") or cfg.get("arbitrage") or cfg.get("embedded_llm")
            if isinstance(s2_cfg, Mapping):
                candidate = (
                    s2_cfg.get("floor_model")
                    or s2_cfg.get("model")
                    or s2_cfg.get("model_id")
                )
                if isinstance(candidate, str) and candidate.strip():
                    s2_model = candidate.strip()

            models_cfg = cfg.get("models")
            if isinstance(models_cfg, Mapping):
                s1_cand = models_cfg.get("s1") or models_cfg.get("jev")
                if isinstance(s1_cand, str) and s1_cand.strip():
                    s1_model = s1_cand.strip()
                s2_cand = models_cfg.get("s2_floor") or models_cfg.get("s2")
                if isinstance(s2_cand, str) and s2_cand.strip():
                    s2_model = s2_cand.strip()

    return {
        "s0": "blood-s0-local",
        "s1": s1_model,
        "s2": s2_model,
        "subscription_harness": "subscription-harness-subsidized",
        "smartscript": "smartscript-federated",
    }


def classify_provenance(record: Mapping[str, Any]) -> str:
    """Return 'live_verified' only with explicit live evidence and no non-live markers."""
    for flag_key in ("synthetic", "dry_run", "unit_test", "mock", "mocked", "is_mock", "simulated"):
        val = record.get(flag_key)
        if val is True:
            return "unit_verified"
        if isinstance(val, str) and val.strip().lower() in {"true", "1", "yes"}:
            return "unit_verified"

    for str_key in ("provenance", "execution_mode", "mode", "source_mode", "env"):
        val = record.get(str_key)
        if isinstance(val, str):
            norm = val.strip().lower()
            if norm in _NON_LIVE_TOKENS:
                return "unit_verified"

    prov = record.get("provenance")
    if isinstance(prov, str) and prov.strip().lower() == "live_verified":
        return "live_verified"
    if record.get("live_execution") is True:
        return "live_verified"
    exec_mode = record.get("execution_mode")
    if isinstance(exec_mode, str) and exec_mode.strip().lower() == "live":
        return "live_verified"
    mode = record.get("mode")
    if isinstance(mode, str) and mode.strip().lower() == "live":
        return "live_verified"
    return "unit_verified"


def _aggregate_provenance(live_count: int, unit_count: int) -> str:
    if live_count > 0 and unit_count == 0:
        return "live_verified"
    return "unit_verified"


@dataclass
class ReceiptRecord:
    repo_label: str
    source: str
    tier: str
    timestamp: float
    cost_usd: float = 0.0
    baseline_cost_usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: float = 0.0
    prs_merged: int = 0
    tasks_completed: int = 0
    model: str = ""
    shift_id: str = ""
    smartscript_reused: bool = False
    smartscript_zero_dollar_hit: bool = False
    provenance: str = "unit_verified"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class TierMixMetrics:
    s0_count: int = 0
    s1_count: int = 0
    s2_count: int = 0
    subscription_harness_count: int = 0
    smartscript_count: int = 0
    s0_share: float = 0.0
    s1_share: float = 0.0
    s2_share: float = 0.0
    subscription_harness_share: float = 0.0
    smartscript_share: float = 0.0
    s0_cost_usd: float = 0.0
    s1_cost_usd: float = 0.0
    s2_cost_usd: float = 0.0
    subscription_harness_cost_usd: float = 0.0
    smartscript_cost_usd: float = 0.0
    s0_avg_latency_ms: float = 0.0
    s1_avg_latency_ms: float = 0.0
    s2_avg_latency_ms: float = 0.0
    subscription_harness_avg_latency_ms: float = 0.0
    smartscript_avg_latency_ms: float = 0.0
    three_gear_coverage_share: float = 0.0


@dataclass
class ShiftMetrics:
    shift_id: str
    window_start: float
    window_end: float
    shift_hours: float
    repo_count: int
    receipt_count: int
    prs_merged: int
    tasks_completed: int
    pr_throughput_per_hour: float
    total_cost_usd: float
    baseline_cost_usd: float
    usd_per_task: float
    arbitrage_savings_usd: float
    arbitrage_savings_pct: float
    smartscript_reuse_count: int
    smartscript_zero_dollar_hits: int
    smartscript_zero_dollar_hit_ratio: float
    live_verified_count: int
    unit_verified_count: int
    provenance: str
    tier_mix: TierMixMetrics


@dataclass
class CompoundingDelta:
    from_shift_id: str
    to_shift_id: str
    pr_throughput_delta_per_hour: float
    pr_throughput_delta_pct: float
    usd_per_task_delta: float
    usd_per_task_delta_pct: float
    arbitrage_savings_usd_delta: float
    smartscript_hit_ratio_delta: float


@dataclass
class DashboardSnapshot:
    generated_at: str
    repo_labels: list[str]
    repo_count: int
    shift_hours: float
    tier_models: dict[str, str]
    total_receipts: int
    total_prs_merged: int
    total_tasks_completed: int
    total_cost_usd: float
    total_baseline_cost_usd: float
    total_arbitrage_savings_usd: float
    total_arbitrage_savings_pct: float
    overall_usd_per_task: float
    overall_pr_throughput_per_hour: float
    overall_smartscript_zero_dollar_hit_ratio: float
    live_verified_count: int
    unit_verified_count: int
    provenance: str
    tier_mix: TierMixMetrics
    shifts: list[ShiftMetrics]
    compounding_deltas: list[CompoundingDelta]
    latest_delta: CompoundingDelta | None
    three_gear_pareto_summary: dict[str, Any] = field(default_factory=dict)
    backpressure_telemetry: dict[str, Any] = field(default_factory=dict)


def _require_finite_float(value: Any, name: str, *, allow_negative: bool = True) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite float, got bool")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite float, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if not allow_negative and parsed < 0.0:
        raise ValueError(f"{name} must be non-negative, got {parsed!r}")
    return parsed


def _require_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative int, got bool")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{name} must be a non-negative int, got {value!r}")
        parsed = int(value)
    else:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    if parsed < 0:
        raise ValueError(f"{name} must be non-negative, got {parsed!r}")
    return parsed


def _safe_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected finite float, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"Expected finite float, got {value!r}")
    return parsed


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"Expected int, got bool ({value!r})")
    if isinstance(value, int):
        return value
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Expected int, got {value!r}") from exc
    if not math.isfinite(parsed) or not parsed.is_integer():
        raise ValueError(f"Expected finite integer value, got {value!r}")
    return int(parsed)


def _parse_timestamp(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool):
        raise ValueError(f"timestamp must not be bool: {value!r}")
    if isinstance(value, (int, float)):
        ts = float(value)
        if not math.isfinite(ts):
            raise ValueError(f"timestamp must be finite, got {value!r}")
        # Normalize millisecond epoch timestamps
        if ts > 1e12:
            ts /= 1000.0
        return ts
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return 0.0
        try:
            ts = float(raw)
        except ValueError:
            ts = None
        if ts is not None:
            if not math.isfinite(ts):
                raise ValueError(f"timestamp must be finite, got {value!r}")
            if ts > 1e12:
                ts /= 1000.0
            return ts
        iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _read_json_or_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return records

    suffix = path.suffix.lower()
    if suffix == ".jsonl":
        for line_no, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Malformed JSONL in {path} line {line_no}: {exc}") from exc
            if not isinstance(parsed, Mapping):
                raise ValueError(
                    f"Expected JSON object in {path} line {line_no}, got {type(parsed).__name__}"
                )
            records.append(dict(parsed))
        return records

    stripped = text.strip()
    if not stripped:
        return records
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as json_exc:
        # Fallback: try JSONL even if extension is .json
        for line_no, line in enumerate(text.splitlines(), start=1):
            line_s = line.strip()
            if not line_s:
                continue
            try:
                item = json.loads(line_s)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Malformed JSON/JSONL in {path} line {line_no}: {exc}"
                ) from json_exc
            if not isinstance(item, Mapping):
                raise ValueError(
                    f"Expected JSON object in {path} line {line_no}, got {type(item).__name__}"
                )
            records.append(dict(item))
        return records

    if isinstance(parsed, list):
        for idx, item in enumerate(parsed):
            if not isinstance(item, Mapping):
                raise ValueError(
                    f"Expected JSON object in {path} index {idx}, got {type(item).__name__}"
                )
            records.append(dict(item))
    elif isinstance(parsed, Mapping):
        for container_key in ("records", "receipts", "entries", "items", "benchmarks"):
            nested = parsed.get(container_key)
            if isinstance(nested, list):
                for idx, item in enumerate(nested):
                    if not isinstance(item, Mapping):
                        raise ValueError(
                            f"Expected JSON object in {path} {container_key}[{idx}], "
                            f"got {type(item).__name__}"
                        )
                    records.append(dict(item))
                return records
        records.append(dict(parsed))
    else:
        raise ValueError(
            f"Expected JSON object or array in {path}, got {type(parsed).__name__}"
        )
    return records


def _normalize_tier(raw_tier: str, default_tier: str) -> str:
    val = raw_tier.strip().lower()
    if val in {"s0", "blood", "local"}:
        return "s0"
    if val in {"s1", "jev", "hosted_jev"}:
        return "s1"
    if val in {"s2", "floor", "s2_floor", "arbitrage"}:
        return "s2"
    if val in {"subscription_harness", "subscription", "harness", "subsidized", "sub_harness"}:
        return "subscription_harness"
    if val in {"smartscript", "smart_script", "script", "federated"}:
        return "smartscript"
    return default_tier


def _record_from_mapping(
    row: Mapping[str, Any],
    *,
    repo_label: str,
    source: str,
    default_tier: str,
) -> ReceiptRecord:
    if not isinstance(row, Mapping):
        raise ValueError(f"Expected mapping row for receipt record, got {type(row).__name__}")
    raw_tier = str(row.get("tier") or "")
    tier = _normalize_tier(raw_tier, default_tier)
    cost = _safe_float(
        row.get("cost_usd")
        if "cost_usd" in row
        else row.get("actual_cost_usd", row.get("spend_usd", row.get("cost", 0.0)))
    )
    if cost < 0.0:
        raise ValueError(f"cost_usd must be non-negative, got {cost!r}")
    baseline = _safe_float(
        row.get("baseline_cost_usd")
        if "baseline_cost_usd" in row
        else row.get("reference_cost_usd", row.get("unoptimized_cost_usd", cost))
    )
    if baseline < 0.0:
        raise ValueError(f"baseline_cost_usd must be non-negative, got {baseline!r}")
    baseline = max(baseline, cost)

    tokens_in = _safe_int(row.get("tokens_in", row.get("input_tokens", row.get("prompt_tokens", 0))))
    if tokens_in < 0:
        raise ValueError(f"tokens_in must be non-negative, got {tokens_in!r}")
    tokens_out = _safe_int(row.get("tokens_out", row.get("output_tokens", row.get("completion_tokens", 0))))
    if tokens_out < 0:
        raise ValueError(f"tokens_out must be non-negative, got {tokens_out!r}")
    latency_ms = _safe_float(row.get("latency_ms", row.get("duration_ms", 0.0)))
    if latency_ms < 0.0:
        raise ValueError(f"latency_ms must be non-negative, got {latency_ms!r}")
    prs_merged = _safe_int(row.get("prs_merged", row.get("pr_count", row.get("prs", 0))))
    if prs_merged < 0:
        raise ValueError(f"prs_merged must be non-negative, got {prs_merged!r}")
    tasks = _safe_int(row.get("tasks_completed", row.get("tasks", row.get("task_count", 1))))
    if tasks < 0:
        raise ValueError(f"tasks_completed must be non-negative, got {tasks!r}")
    if tasks <= 0:
        tasks = 1 if (prs_merged == 0) else prs_merged

    ts = _parse_timestamp(
        row.get("timestamp")
        or row.get("ts")
        or row.get("created_at")
        or row.get("recorded_at")
    )
    if ts < 0.0:
        raise ValueError(f"timestamp must be non-negative, got {ts!r}")
    model = str(row.get("model") or row.get("model_id") or "")
    shift_id = str(row.get("shift_id") or row.get("shift") or "")

    reused = bool(
        row.get("smartscript_reused")
        or row.get("reused")
        or row.get("cache_hit")
        or (source == "smartscript" and str(row.get("event") or "").lower() in {"reuse", "hit", "executed", ""})
    )
    zero_hit = bool(
        row.get("smartscript_zero_dollar_hit")
        or (tier == "smartscript" and cost <= 0.0)
        or (reused and cost <= 0.0)
    )
    provenance = classify_provenance(row)

    return ReceiptRecord(
        repo_label=repo_label,
        source=source,
        tier=tier,
        timestamp=ts,
        cost_usd=cost,
        baseline_cost_usd=baseline,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        latency_ms=latency_ms,
        prs_merged=prs_merged,
        tasks_completed=tasks,
        model=redact_text(model),
        shift_id=redact_text(shift_id),
        smartscript_reused=reused,
        smartscript_zero_dollar_hit=zero_hit,
        provenance=provenance,
    )


def _collect_sqlite_ledger(db_path: Path, repo_label: str) -> list[ReceiptRecord]:
    records: list[ReceiptRecord] = []
    if not db_path.is_file():
        return records
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        try:
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
        except sqlite3.Error:
            return records

    try:
        tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        for table in tables:
            try:
                cols_info = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            except sqlite3.Error:
                continue
            col_names = {str(c[1]).lower() for c in cols_info}
            if not col_names:
                continue
            # Inspect tables that look like receipt/spend/ledger rows
            interesting = col_names & {
                "cost_usd",
                "actual_cost_usd",
                "spend_usd",
                "cost",
                "model",
                "model_id",
                "tokens_in",
                "input_tokens",
                "tokens_out",
                "output_tokens",
                "timestamp",
                "created_at",
                "ts",
            }
            if not interesting:
                continue
            try:
                rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            except sqlite3.Error:
                continue
            for row in rows:
                mapping = dict(row)
                model_hint = str(mapping.get("model") or mapping.get("model_id") or "").lower()
                default_tier = "s2" if ("floor" in model_hint or "deepseek" in model_hint) else "s1"
                records.append(
                    _record_from_mapping(
                        mapping,
                        repo_label=repo_label,
                        source="budget_ledger_sqlite",
                        default_tier=default_tier,
                    )
                )
    finally:
        conn.close()
    return records


def collect_repo_receipts(
    repo_root: Path,
    *,
    repo_label: str | None = None,
) -> list[ReceiptRecord]:
    """Scan all 4 receipt sources in a repository with zero static caps."""
    root = Path(repo_root)
    label = sanitize_repo_label(repo_label if repo_label is not None else root)
    ops_dir = root / ".ops"
    if not ops_dir.exists():
        return []

    records: list[ReceiptRecord] = []

    # 1. S0 Blood benchmarks
    for pattern in ("blood_benchmarks*.json", "blood_benchmarks*.jsonl"):
        for path in sorted(ops_dir.glob(pattern)):
            for row in _read_json_or_jsonl(path):
                records.append(
                    _record_from_mapping(row, repo_label=label, source="s0_blood", default_tier="s0")
                )
    benchmarks_dir = ops_dir / "benchmarks"
    if benchmarks_dir.is_dir():
        for pattern in ("*.json", "*.jsonl"):
            for path in sorted(benchmarks_dir.glob(pattern)):
                for row in _read_json_or_jsonl(path):
                    records.append(
                        _record_from_mapping(row, repo_label=label, source="s0_blood", default_tier="s0")
                    )

    # 2. Hosted Jev ledgers
    jev_jsonl = ops_dir / "jev_receipts.jsonl"
    if jev_jsonl.is_file():
        for row in _read_json_or_jsonl(jev_jsonl):
            records.append(
                _record_from_mapping(row, repo_label=label, source="hosted_jev", default_tier="s1")
            )
    budget_sqlite = ops_dir / "budget_ledger.sqlite"
    if budget_sqlite.is_file():
        records.extend(_collect_sqlite_ledger(budget_sqlite, label))

    # 3. S2 :floor arbitrage caches
    for filename in (
        "s2_arbitrage_cache.json",
        "s2_arbitrage_cache.jsonl",
        "s2_floor_cache.json",
        "s2_floor_cache.jsonl",
    ):
        path = ops_dir / filename
        if path.is_file():
            for row in _read_json_or_jsonl(path):
                records.append(
                    _record_from_mapping(row, repo_label=label, source="s2_floor_cache", default_tier="s2")
                )

    # 4. Federated SmartScript reuse logs
    for rel in (
        Path("smartscripts") / "exec_receipts.jsonl",
        Path("capability_ledger.jsonl"),
        Path("smartscripts") / "reuse_log.jsonl",
    ):
        path = ops_dir / rel
        if path.is_file():
            for row in _read_json_or_jsonl(path):
                records.append(
                    _record_from_mapping(row, repo_label=label, source="smartscript", default_tier="smartscript")
                )

    return records


def _compute_tier_mix(records: Sequence[ReceiptRecord]) -> TierMixMetrics:
    counts = {"s0": 0, "s1": 0, "s2": 0, "subscription_harness": 0, "smartscript": 0}
    costs = {"s0": 0.0, "s1": 0.0, "s2": 0.0, "subscription_harness": 0.0, "smartscript": 0.0}
    lat_sums = {"s0": 0.0, "s1": 0.0, "s2": 0.0, "subscription_harness": 0.0, "smartscript": 0.0}
    for rec in records:
        tier = rec.tier if rec.tier in counts else "s1"
        counts[tier] += 1
        costs[tier] += rec.cost_usd
        lat_sums[tier] += rec.latency_ms

    total = sum(counts.values())

    def _share(t: str) -> float:
        return (counts[t] / total) if total > 0 else 0.0

    def _avg_lat(t: str) -> float:
        return (lat_sums[t] / counts[t]) if counts[t] > 0 else 0.0

    three_gear_total = counts["s0"] + counts["s1"] + counts["s2"] + counts["subscription_harness"]
    three_gear_coverage = (three_gear_total / total) if total > 0 else 0.0

    return TierMixMetrics(
        s0_count=counts["s0"],
        s1_count=counts["s1"],
        s2_count=counts["s2"],
        subscription_harness_count=counts["subscription_harness"],
        smartscript_count=counts["smartscript"],
        s0_share=_share("s0"),
        s1_share=_share("s1"),
        s2_share=_share("s2"),
        subscription_harness_share=_share("subscription_harness"),
        smartscript_share=_share("smartscript"),
        s0_cost_usd=costs["s0"],
        s1_cost_usd=costs["s1"],
        s2_cost_usd=costs["s2"],
        subscription_harness_cost_usd=costs["subscription_harness"],
        smartscript_cost_usd=costs["smartscript"],
        s0_avg_latency_ms=_avg_lat("s0"),
        s1_avg_latency_ms=_avg_lat("s1"),
        s2_avg_latency_ms=_avg_lat("s2"),
        subscription_harness_avg_latency_ms=_avg_lat("subscription_harness"),
        smartscript_avg_latency_ms=_avg_lat("smartscript"),
        three_gear_coverage_share=three_gear_coverage,
    )


def _compute_compounding_delta(prev_shift: ShiftMetrics, curr_shift: ShiftMetrics) -> CompoundingDelta:
    tp_delta = curr_shift.pr_throughput_per_hour - prev_shift.pr_throughput_per_hour
    tp_pct = (
        (tp_delta / prev_shift.pr_throughput_per_hour) * 100.0
        if prev_shift.pr_throughput_per_hour > 0
        else 0.0
    )
    upt_delta = curr_shift.usd_per_task - prev_shift.usd_per_task
    upt_pct = (
        (upt_delta / prev_shift.usd_per_task) * 100.0
        if prev_shift.usd_per_task > 0
        else 0.0
    )
    return CompoundingDelta(
        from_shift_id=prev_shift.shift_id,
        to_shift_id=curr_shift.shift_id,
        pr_throughput_delta_per_hour=tp_delta,
        pr_throughput_delta_pct=tp_pct,
        usd_per_task_delta=upt_delta,
        usd_per_task_delta_pct=upt_pct,
        arbitrage_savings_usd_delta=curr_shift.arbitrage_savings_usd - prev_shift.arbitrage_savings_usd,
        smartscript_hit_ratio_delta=(
            curr_shift.smartscript_zero_dollar_hit_ratio
            - prev_shift.smartscript_zero_dollar_hit_ratio
        ),
    )


def build_dashboard_snapshot(
    repo_roots: Sequence[str | Path],
    *,
    shift_hours: float = 8.0,
    explicit_receipts: Sequence[ReceiptRecord] | None = None,
    backpressure_samples: Sequence[Any] | None = None,
) -> DashboardSnapshot:
    """Aggregate multi-repo receipts into a compounding dashboard snapshot."""
    safe_shift_hours = _require_finite_float(shift_hours, "shift_hours")
    if safe_shift_hours <= 0.0:
        raise ValueError(f"shift_hours must be > 0, got {safe_shift_hours!r}")
    window_sec = safe_shift_hours * 3600.0

    repo_labels: list[str] = []
    all_receipts: list[ReceiptRecord] = []

    first_root = Path(repo_roots[0]) if repo_roots else None
    tier_models = resolve_tier_models(first_root)

    for root in repo_roots:
        p = Path(root)
        label = sanitize_repo_label(p)
        if label not in repo_labels:
            repo_labels.append(label)
        all_receipts.extend(collect_repo_receipts(p, repo_label=label))

    if explicit_receipts is not None:
        for rec in explicit_receipts:
            _require_finite_float(rec.timestamp, "timestamp", allow_negative=False)
            _require_finite_float(rec.cost_usd, "cost_usd", allow_negative=False)
            _require_finite_float(rec.baseline_cost_usd, "baseline_cost_usd", allow_negative=False)
            _require_finite_float(rec.latency_ms, "latency_ms", allow_negative=False)
            _require_non_negative_int(rec.tokens_in, "tokens_in")
            _require_non_negative_int(rec.tokens_out, "tokens_out")
            _require_non_negative_int(rec.prs_merged, "prs_merged")
            _require_non_negative_int(rec.tasks_completed, "tasks_completed")
            sanitized_label = sanitize_repo_label(rec.repo_label)
            if sanitized_label not in repo_labels:
                repo_labels.append(sanitized_label)
            all_receipts.append(rec)

    # Bucket receipts by explicit shift_id or shift_hours window
    buckets: dict[str, list[ReceiptRecord]] = {}
    for rec in all_receipts:
        if rec.shift_id:
            key = rec.shift_id
        elif rec.timestamp > 0:
            bucket_idx = int(rec.timestamp // window_sec)
            bucket_start = bucket_idx * window_sec
            dt = datetime.fromtimestamp(bucket_start, tz=timezone.utc)
            key = dt.strftime("%Y-%m-%dT%HZ")
        else:
            key = "unbucketed"
        buckets.setdefault(key, []).append(rec)

    shifts: list[ShiftMetrics] = []
    for shift_id in sorted(buckets.keys()):
        recs = buckets[shift_id]
        timestamps = [r.timestamp for r in recs if r.timestamp > 0]
        w_start = min(timestamps) if timestamps else 0.0
        w_end = max(timestamps) if timestamps else w_start + window_sec
        prs = sum(r.prs_merged for r in recs)
        tasks = sum(r.tasks_completed for r in recs)
        total_cost = sum(r.cost_usd for r in recs)
        baseline_cost = sum(max(r.baseline_cost_usd, r.cost_usd) for r in recs)
        savings_usd = max(0.0, baseline_cost - total_cost)
        savings_pct = (savings_usd / baseline_cost * 100.0) if baseline_cost > 0 else 0.0
        ss_reuse = sum(1 for r in recs if r.smartscript_reused)
        ss_zero = sum(1 for r in recs if r.smartscript_zero_dollar_hit)
        ss_ratio = (ss_zero / ss_reuse) if ss_reuse > 0 else 0.0
        live_cnt = sum(1 for r in recs if r.provenance == "live_verified")
        unit_cnt = len(recs) - live_cnt
        shift_repos = {sanitize_repo_label(r.repo_label) for r in recs}

        shifts.append(
            ShiftMetrics(
                shift_id=shift_id,
                window_start=w_start,
                window_end=w_end,
                shift_hours=safe_shift_hours,
                repo_count=len(shift_repos),
                receipt_count=len(recs),
                prs_merged=prs,
                tasks_completed=tasks,
                pr_throughput_per_hour=prs / safe_shift_hours,
                total_cost_usd=total_cost,
                baseline_cost_usd=baseline_cost,
                usd_per_task=(total_cost / tasks) if tasks > 0 else 0.0,
                arbitrage_savings_usd=savings_usd,
                arbitrage_savings_pct=savings_pct,
                smartscript_reuse_count=ss_reuse,
                smartscript_zero_dollar_hits=ss_zero,
                smartscript_zero_dollar_hit_ratio=ss_ratio,
                live_verified_count=live_cnt,
                unit_verified_count=unit_cnt,
                provenance=_aggregate_provenance(live_cnt, unit_cnt),
                tier_mix=_compute_tier_mix(recs),
            )
        )

    deltas: list[CompoundingDelta] = [
        _compute_compounding_delta(shifts[i - 1], shifts[i])
        for i in range(1, len(shifts))
    ]
    latest_delta = deltas[-1] if deltas else None

    total_prs = sum(r.prs_merged for r in all_receipts)
    total_tasks = sum(r.tasks_completed for r in all_receipts)
    total_cost = sum(r.cost_usd for r in all_receipts)
    total_baseline = sum(max(r.baseline_cost_usd, r.cost_usd) for r in all_receipts)
    total_savings = max(0.0, total_baseline - total_cost)
    total_savings_pct = (total_savings / total_baseline * 100.0) if total_baseline > 0 else 0.0
    total_ss_reuse = sum(1 for r in all_receipts if r.smartscript_reused)
    total_ss_zero = sum(1 for r in all_receipts if r.smartscript_zero_dollar_hit)
    total_hours = safe_shift_hours * max(1, len(shifts))
    live_total = sum(1 for r in all_receipts if r.provenance == "live_verified")
    unit_total = len(all_receipts) - live_total

    overall_tier_mix = _compute_tier_mix(all_receipts)
    active_tiers = [
        name
        for name, cnt in (
            ("s0", overall_tier_mix.s0_count),
            ("s1", overall_tier_mix.s1_count),
            ("s2", overall_tier_mix.s2_count),
            ("subscription_harness", overall_tier_mix.subscription_harness_count),
        )
        if cnt > 0
    ]
    three_gear_pareto_summary: dict[str, Any] = {
        "framing": "3gear_pareto_uplift",
        "s0_count": overall_tier_mix.s0_count,
        "s1_count": overall_tier_mix.s1_count,
        "s2_count": overall_tier_mix.s2_count,
        "subscription_harness_count": overall_tier_mix.subscription_harness_count,
        "smartscript_count": overall_tier_mix.smartscript_count,
        "three_gear_tiers_active": active_tiers,
        "three_gear_coverage_share": overall_tier_mix.three_gear_coverage_share,
        "pareto_uplift_ready": len(active_tiers) >= 3,
    }

    bp_tracker = BackpressureTracker()
    if backpressure_samples is not None:
        for sample in backpressure_samples:
            if isinstance(sample, BackpressureSample):
                bp_tracker.record(sample)
            elif isinstance(sample, Mapping):
                bp_tracker.record_from_mapping(sample)
    for rec in all_receipts:
        meta = rec.metadata if isinstance(rec.metadata, Mapping) else {}
        has_bp_meta = any(
            k in meta
            for k in (
                "ram_utilization",
                "ram_pct",
                "ram_available_mb",
                "cpu_utilization",
                "cpu_pct",
                "cpu_load",
                "http_429_count",
                "status_code",
                "retry_after_seconds",
                "retry_after",
                "Retry-After",
                "headers",
            )
        )
        if has_bp_meta or rec.latency_ms > 0.0:
            bp_mapping: dict[str, Any] = {
                "latency_ms": rec.latency_ms if rec.latency_ms > 0.0 else None,
                "timestamp": rec.timestamp,
                "source": rec.source,
            }
            for k, v in meta.items():
                bp_mapping[k] = v
            bp_tracker.record_from_mapping(bp_mapping)
    bp_summary_dict = bp_tracker.summary().to_dict() if bp_tracker.samples else {}

    return DashboardSnapshot(
        generated_at=datetime.now(tz=timezone.utc).isoformat(),
        repo_labels=repo_labels,
        repo_count=len(repo_labels),
        shift_hours=safe_shift_hours,
        tier_models=tier_models,
        total_receipts=len(all_receipts),
        total_prs_merged=total_prs,
        total_tasks_completed=total_tasks,
        total_cost_usd=total_cost,
        total_baseline_cost_usd=total_baseline,
        total_arbitrage_savings_usd=total_savings,
        total_arbitrage_savings_pct=total_savings_pct,
        overall_usd_per_task=(total_cost / total_tasks) if total_tasks > 0 else 0.0,
        overall_pr_throughput_per_hour=total_prs / total_hours,
        overall_smartscript_zero_dollar_hit_ratio=(
            (total_ss_zero / total_ss_reuse) if total_ss_reuse > 0 else 0.0
        ),
        live_verified_count=live_total,
        unit_verified_count=unit_total,
        provenance=_aggregate_provenance(live_total, unit_total),
        tier_mix=overall_tier_mix,
        shifts=shifts,
        compounding_deltas=deltas,
        latest_delta=latest_delta,
        three_gear_pareto_summary=three_gear_pareto_summary,
        backpressure_telemetry=bp_summary_dict,
    )


def snapshot_to_dict(snapshot: DashboardSnapshot) -> dict[str, Any]:
    """Convert a DashboardSnapshot to a privacy-redacted plain dict."""
    raw = asdict(snapshot)
    return sanitize_payload(raw)


def render_dashboard_markdown(snapshot: DashboardSnapshot) -> str:
    """Render a concise Markdown summary and tables for a DashboardSnapshot."""
    lines: list[str] = [
        "# Live Autonomous Multi-Repo Economic Compounding Dashboard",
        "",
        f"- **Generated At:** {snapshot.generated_at}",
        f"- **Provenance:** `{snapshot.provenance}` (live: {snapshot.live_verified_count}, unit: {snapshot.unit_verified_count})",
        f"- **Repositories ({snapshot.repo_count}):** {', '.join(snapshot.repo_labels) or 'none'}",
        f"- **Tier Models:** S1 `{snapshot.tier_models.get('s1', '')}` | S2 `{snapshot.tier_models.get('s2', '')}`",
        f"- **Total Receipts:** {snapshot.total_receipts} | **PRs Merged:** {snapshot.total_prs_merged} | **Tasks:** {snapshot.total_tasks_completed}",
        f"- **Throughput:** {snapshot.overall_pr_throughput_per_hour:.3f} PR/hr | **Cost/Task:** ${snapshot.overall_usd_per_task:.6f}",
        f"- **Arbitrage Savings:** ${snapshot.total_arbitrage_savings_usd:.6f} ({snapshot.total_arbitrage_savings_pct:.2f}%)",
        f"- **SmartScript $0 Hit Ratio:** {snapshot.overall_smartscript_zero_dollar_hit_ratio:.2%}",
        f"- **3-Gear Pareto Uplift Coverage:** {snapshot.tier_mix.three_gear_coverage_share:.2%} (active tiers: {', '.join(snapshot.three_gear_pareto_summary.get('three_gear_tiers_active', [])) or 'none'})",
        "",
        "## Tier Mix",
        "",
        "| Tier | Count | Share | Cost (USD) | Avg Latency (ms) |",
        "|------|------:|------:|-----------:|-----------------:|",
        f"| S0 | {snapshot.tier_mix.s0_count} | {snapshot.tier_mix.s0_share:.2%} | ${snapshot.tier_mix.s0_cost_usd:.6f} | {snapshot.tier_mix.s0_avg_latency_ms:.2f} |",
        f"| S1 | {snapshot.tier_mix.s1_count} | {snapshot.tier_mix.s1_share:.2%} | ${snapshot.tier_mix.s1_cost_usd:.6f} | {snapshot.tier_mix.s1_avg_latency_ms:.2f} |",
        f"| S2 | {snapshot.tier_mix.s2_count} | {snapshot.tier_mix.s2_share:.2%} | ${snapshot.tier_mix.s2_cost_usd:.6f} | {snapshot.tier_mix.s2_avg_latency_ms:.2f} |",
        f"| Subscription Harness | {snapshot.tier_mix.subscription_harness_count} | {snapshot.tier_mix.subscription_harness_share:.2%} | ${snapshot.tier_mix.subscription_harness_cost_usd:.6f} | {snapshot.tier_mix.subscription_harness_avg_latency_ms:.2f} |",
        f"| SmartScript | {snapshot.tier_mix.smartscript_count} | {snapshot.tier_mix.smartscript_share:.2%} | ${snapshot.tier_mix.smartscript_cost_usd:.6f} | {snapshot.tier_mix.smartscript_avg_latency_ms:.2f} |",
        "",
        "## Shifts",
        "",
        "| Shift | Provenance | PRs | PR/hr | USD/Task | Savings (USD) | Savings % | SmartScript $0 Hit Ratio |",
        "|-------|------------|----:|------:|---------:|--------------:|----------:|-------------------------:|",
    ]
    for s in snapshot.shifts:
        lines.append(
            f"| `{s.shift_id}` | `{s.provenance}` | {s.prs_merged} | "
            f"{s.pr_throughput_per_hour:.3f} | ${s.usd_per_task:.6f} | "
            f"${s.arbitrage_savings_usd:.6f} | {s.arbitrage_savings_pct:.2f}% | "
            f"{s.smartscript_zero_dollar_hit_ratio:.2%} |"
        )
    if snapshot.latest_delta is not None:
        d = snapshot.latest_delta
        lines.extend([
            "",
            "## Latest Compounding Delta",
            "",
            f"- **Transition:** `{d.from_shift_id}` -> `{d.to_shift_id}`",
            f"- **PR/hr Delta:** {d.pr_throughput_delta_per_hour:+.3f} ({d.pr_throughput_delta_pct:+.2f}%)",
            f"- **USD/Task Delta:** ${d.usd_per_task_delta:+.6f} ({d.usd_per_task_delta_pct:+.2f}%)",
            f"- **Arbitrage Savings Delta:** ${d.arbitrage_savings_usd_delta:+.6f}",
            f"- **SmartScript $0 Hit Ratio Delta:** {d.smartscript_hit_ratio_delta:+.2%}",
        ])
    if snapshot.backpressure_telemetry:
        bp = snapshot.backpressure_telemetry
        dec = bp.get("decision", {}) if isinstance(bp.get("decision"), Mapping) else {}
        lines.extend([
            "",
            "## Adaptive Backpressure",
            "",
            f"- **Pressure Level:** `{dec.get('pressure_level', 'nominal')}` ({dec.get('recovery_state', 'steady_nominal')})",
            f"- **Concurrency Multiplier:** {float(dec.get('concurrency_multiplier', 1.0)):.2f}x",
            f"- **Recommended Backoff:** {float(dec.get('backoff_seconds', 0.0)):.2f}s",
            f"- **Samples:** {int(bp.get('sample_count', 0))} | **HTTP 429s:** {int(bp.get('total_http_429_count', 0))}",
        ])
    return redact_text("\n".join(lines) + "\n")


__all__ = [
    "CompoundingDelta",
    "DashboardSnapshot",
    "ReceiptRecord",
    "ShiftMetrics",
    "TierMixMetrics",
    "build_dashboard_snapshot",
    "classify_provenance",
    "collect_repo_receipts",
    "redact_text",
    "render_dashboard_markdown",
    "resolve_tier_models",
    "sanitize_payload",
    "sanitize_repo_label",
    "snapshot_to_dict",
]
