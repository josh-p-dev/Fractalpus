"""Rev 65 Yin-Yang Hook & Lane Accelerators (pure Python 3.10+ stdlib, Bucket-A safe).

Provides three fail-open, pre-egress-redacted capabilities backed by embedded
OpenRouter ``deepseek/deepseek-v4.1-flash-1214`` with deterministic S0 fallbacks:

1. ``summarize_spooled_output``: Semantic Log Spooler for >8KB tool outputs with
   SHA-256 content caching and mandatory secret/path redaction.
2. ``synthesize_lane_briefing``: L0-L4 Pre-Dispatch Context Synthesizer producing
   a surgical <=150-word briefing (pure-stdlib fast-path when <=24 words).
3. ``distill_trace_candidates``: Read-only Stop/Sleep Trace Semantic Distiller
   emitting candidate ArrivalTablet + SmartScript JSON structures.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.infra.resilience import CircuitRegistry
from fractalpus.intel.openrouter_client import (
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OpenRouterClient,
    resolve_openrouter_key,
)

DEFAULT_OPENROUTER_MODEL = OPENROUTER_DEEPSEEK_V41_1214_MODEL
DEFAULT_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_SPOOL_THRESHOLD_BYTES = 65_536
DEFAULT_TIMEOUT_SECONDS = 6.0

ENGINE_EMBEDDED_S2 = "embedded_s2_deepseek_v4_1_1214"
ENGINE_S0_DETERMINISTIC = "s0_deterministic_excerpt"
ENGINE_S0_COMPACT = "s0_compact"

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SUMMARY_MEM_CACHE: dict[str, dict[str, Any]] = {}
_CIRCUIT_REGISTRY = CircuitRegistry()

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._-]{16,}\b"), r"\1[REDACTED_TOKEN]"),
)

_HOME_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:\\{1,2}Users\\{1,2}[^\\\s\"'<>|]+", re.IGNORECASE),
    re.compile(r"[A-Za-z]:/Users/[^/\s\"'<>|]+", re.IGNORECASE),
    re.compile(r"/Users/[^/\s\"'<>|]+"),
    re.compile(r"/home/[^/\s\"'<>|]+"),
)

_FILE_LINE_RE = re.compile(
    r"(?:File \"([^\"]+)\", line (\d+)|([A-Za-z0-9_./\\-]+\.[A-Za-z0-9]{1,8}):(\d+))"
)
_FAILING_TARGET_RE = re.compile(
    r"^\s*(?:FAILED|ERROR)\s+([^\s]+(?:::[^\s]+)?)",
    re.MULTILINE,
)
_ROOT_FAILURE_RE = re.compile(
    r"(?:AssertionError|RuntimeError|ValueError|TypeError|KeyError|ImportError|ModuleNotFoundError|"
    r"FAILED\s+|ERROR:|Traceback \(most recent call last\)|^E\s{2,})",
    re.MULTILINE,
)
_NEGATION_RE = re.compile(
    r"(?i)(?:\bdon['’]?t\b|\bnever\b|\bdo\s+not\b|\bmust\s+not\b|\binstead\b)"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+")


def extract_negations(text: str) -> list[str]:
    """Extract user prohibitions/negations verbatim in chronological order."""
    if not text:
        return []
    candidates: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or not _NEGATION_RE.search(line):
            continue
        if len(line) > 400:
            parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(line) if p.strip()]
            matched_parts = [p for p in parts if _NEGATION_RE.search(p)]
            candidates.extend(matched_parts if matched_parts else [line])
        else:
            candidates.append(line)
    # Deduplicate keeping the newest (last) chronological occurrence.
    seen: set[str] = set()
    kept_rev: list[str] = []
    for item in reversed(candidates):
        if item not in seen:
            seen.add(item)
            kept_rev.append(item)
    kept_rev.reverse()
    return kept_rev


def truncate_preserving_negations(
    text: str,
    max_chars: int,
    *,
    head_chars: int | None = None,
    tail_chars: int | None = None,
    marker: str = "\n...[middle omitted]...\n",
) -> tuple[str, bool]:
    """Truncate *text* while preserving prohibitions/negations in chronological order.

    Returns ``(truncated_text, history_was_truncated)``. Newest negations are kept
    verbatim when the preserved block must be trimmed, and truncated output is tagged
    with ``history_was_truncated=True``.
    """
    if len(text) <= max_chars:
        return text, False

    negations = extract_negations(text)
    if head_chars is None and tail_chars is None:
        head_len = max_chars // 2
        tail_len = max_chars - head_len
    else:
        head_len = max(0, int(head_chars if head_chars is not None else max_chars // 2))
        tail_len = max(0, int(tail_chars if tail_chars is not None else max_chars - head_len))

    if tail_len > 0:
        truncated_body = text[:head_len] + marker + text[-tail_len:]
    else:
        truncated_body = text[:head_len] + marker

    if not negations:
        header = "[history_was_truncated=True]"
        return f"{header}\n{truncated_body}", True

    header = "[history_was_truncated=True | preserved_negations (chronological, newest last)]"
    # Reserve space for newest negations verbatim; only trim oldest if block is huge.
    neg_budget = max(max_chars // 2, 1024)
    chosen_rev: list[str] = []
    used = 0
    for item in reversed(negations):
        entry = f"- {item}"
        cost = len(entry) + 1
        if chosen_rev and used + cost > neg_budget:
            break
        chosen_rev.append(entry)
        used += cost
    chosen_rev.reverse()
    preserved_block = f"{header}\n" + "\n".join(chosen_rev)
    return f"{truncated_body}\n{preserved_block}", True


def is_embedded_llm_disabled() -> bool:
    """Return True when embedded LLM calls are disabled via environment variable."""
    return os.environ.get("FRACTALPUS_DISABLE_EMBEDDED_LLM", "").strip().lower() in _TRUTHY


def _read_key_file(raw_path: str) -> str:
    """Read an API key from a file path if it exists and is readable (fail-open)."""
    cleaned = raw_path.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    try:
        key_path = Path(cleaned).expanduser()
        if not key_path.is_file():
            return ""
        content = key_path.read_text(encoding="utf-8-sig").strip()
        for line in content.splitlines():
            tok = line.strip()
            if tok and not tok.startswith("#"):
                return tok
    except (OSError, UnicodeError):
        return ""
    return ""


def _read_key_from_json(json_path: Path) -> str:
    """Read OpenRouter API key from a JSON secrets file (zero disk writes, fail-open)."""
    try:
        if not json_path.is_file():
            return ""
        raw = json.loads(json_path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, Mapping):
            for key_name in ("OPENROUTER_API_KEY", "openrouter_api_key"):
                val = raw.get(key_name)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            key_file = raw.get("openrouter_key_file")
            if isinstance(key_file, str) and key_file.strip():
                file_val = _read_key_file(key_file)
                if file_val:
                    return file_val
    except (OSError, ValueError, TypeError):
        return ""
    return ""


def _allow_hkcu_registry_fallback() -> bool:
    """Return True when Windows HKCU\\Environment fallback is permitted (hermetic in pytest)."""
    if os.name != "nt":
        return False
    return not (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("FRACTALPUS_ALLOW_REGISTRY_IN_PYTEST", "").strip() != "1"
    )


def _extract_key_token(raw_value: str | None) -> str:
    """Return the first non-empty, non-comment line from a key string or key file."""
    if not isinstance(raw_value, str):
        return ""
    for line in raw_value.splitlines():
        tok = line.strip()
        if tok and not tok.startswith("#"):
            return tok
    return ""


def _resolve_existing_ops_dir(ops_dir: str | Path | None = None) -> Path | None:
    """Resolve an already-initialized ``.ops`` directory without ever creating it."""
    candidates: list[Path] = []
    if ops_dir is not None:
        try:
            candidates.append(Path(ops_dir))
        except (OSError, TypeError, ValueError):
            pass
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        candidates.append(Path(env_ops))
    try:
        candidates.append(Path.cwd() / ".ops")
    except OSError:
        pass
    for cand in candidates:
        try:
            if cand.is_dir():
                return cand
        except OSError:
            continue
    return None


def resolve_floor_model(model: str | None = None) -> str:
    """Resolve OpenRouter model with universal ``:floor`` price-sorted routing."""
    base = (model or "").strip() or OPENROUTER_DEEPSEEK_V41_1214_MODEL
    if ":" in base:
        return base
    return f"{base}:floor"


def _live_tier_receipts_path(resolved_ops: Path) -> Path:
    return resolved_ops / "cost" / "live_tier_receipts.jsonl"


def _require_non_negative_finite(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(  # noqa: TRY004
            f"{field} must be a non-negative finite number, got {value!r}."
        )
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0:
        raise ValueError(f"{field} must be a non-negative finite number, got {value!r}.")
    return fval


def record_live_tier_receipt(
    *,
    tier: str,
    action: str,
    latency_ms: float,
    success: bool,
    model: str | None = None,
    provider: str | None = None,
    endpoint: str | None = None,
    cost_usd: float | None = None,
    cache_hit: bool = False,
    provenance: str | None = None,
    hosted_jev: bool | None = None,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Record a live S0/S1/S2 execution receipt into ``<ops>/cost/live_tier_receipts.jsonl``.

    Fail-open: only writes when ``_resolve_existing_ops_dir(ops_dir)`` finds an existing
    ``.ops`` directory; never creates ``.ops`` from scratch.
    """
    norm_latency_ms = _require_non_negative_finite(latency_ms, "latency_ms")
    norm_cost_usd: float | None = (
        _require_non_negative_finite(cost_usd, "cost_usd")
        if cost_usd is not None
        else None
    )

    norm_tier = str(tier or "s0").strip().lower()
    if norm_tier not in ("s0", "s1", "s2"):
        norm_tier = "s0"

    if norm_tier == "s1":
        resolved_model = (model or "").strip() or HOSTED_JEV_MODEL_ID
        resolved_provider = (provider or "").strip() or "hosted_jev"
        resolved_endpoint = (endpoint or "").strip() or HOSTED_JEV_ENDPOINT
        resolved_provenance = (provenance or "").strip() or "hosted_jev_live"
        resolved_hosted_jev = True if hosted_jev is None else bool(hosted_jev)
        resolved_cost: float | None = norm_cost_usd
    elif norm_tier == "s2":
        resolved_model = resolve_floor_model(model)
        resolved_provider = (provider or "").strip() or "openrouter_floor"
        resolved_endpoint = (endpoint or "").strip() or DEFAULT_OPENROUTER_URL
        resolved_provenance = (provenance or "").strip() or "openrouter_floor_live"
        resolved_hosted_jev = False if hosted_jev is None else bool(hosted_jev)
        resolved_cost = norm_cost_usd
    else:
        resolved_model = (model or "").strip() or "deterministic_s0"
        resolved_provider = (provider or "").strip() or "local_s0"
        resolved_endpoint = (endpoint or "").strip() or "local"
        resolved_provenance = (provenance or "").strip() or "local_s0_deterministic"
        resolved_hosted_jev = False if hosted_jev is None else bool(hosted_jev)
        resolved_cost = 0.0 if norm_cost_usd is None else norm_cost_usd

    receipt: dict[str, Any] = {
        "schema_version": "live_tier_receipt.v1",
        "timestamp_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "tier": norm_tier,
        "action": str(action or "unknown"),
        "model": resolved_model,
        "provider": resolved_provider,
        "endpoint": resolved_endpoint,
        "latency_ms": round(norm_latency_ms, 3),
        "cost_usd": round(resolved_cost, 9) if resolved_cost is not None else None,
        "cache_hit": bool(cache_hit),
        "success": bool(success),
        "provenance": resolved_provenance,
        "hosted_jev": resolved_hosted_jev,
    }

    resolved_ops = _resolve_existing_ops_dir(ops_dir)
    if resolved_ops is not None:
        try:
            receipts_path = _live_tier_receipts_path(resolved_ops)
            receipts_path.parent.mkdir(parents=True, exist_ok=True)
            with receipts_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(receipt, ensure_ascii=False, sort_keys=True) + "\n")
        except (OSError, TypeError, ValueError):
            pass
    return receipt


def load_live_tier_receipts(ops_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Load live S0/S1/S2 execution receipts from ``<ops>/cost/live_tier_receipts.jsonl``."""
    resolved_ops = _resolve_existing_ops_dir(ops_dir)
    if resolved_ops is None:
        return []
    receipts_path = _live_tier_receipts_path(resolved_ops)
    if not receipts_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        for raw_line in receipts_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    out.append(parsed)
            except (ValueError, TypeError):
                continue
    except OSError:
        return []
    return out


def _before_after_delta(values: Sequence[float]) -> tuple[float | None, float | None, float | None]:
    if not values:
        return None, None, None
    if len(values) == 1:
        v = round(values[0], 6)
        return v, v, 0.0
    mid = len(values) // 2
    before = sum(values[:mid]) / mid
    after = sum(values[mid:]) / (len(values) - mid)
    return round(before, 6), round(after, 6), round(after - before, 6)


def compute_compounding_routing_weights(
    receipts: Sequence[Mapping[str, Any]] | None = None,
    *,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Compute per-tier empirical ROI metrics and normalized adaptive routing weights."""
    loaded: list[Mapping[str, Any]] = (
        list(receipts) if receipts is not None else load_live_tier_receipts(ops_dir=ops_dir)
    )
    by_tier: dict[str, list[Mapping[str, Any]]] = {"s0": [], "s1": [], "s2": []}
    for rec in loaded:
        if not isinstance(rec, Mapping):
            continue
        t = str(rec.get("tier") or "").strip().lower()
        if t in by_tier:
            by_tier[t].append(rec)

    tiers_report: dict[str, dict[str, Any]] = {}
    raw_scores: dict[str, float] = {}
    for tier_name in ("s0", "s1", "s2"):
        items = by_tier[tier_name]
        count = len(items)
        hits = sum(1 for r in items if bool(r.get("success")))
        hit_rate = round(hits / count, 6) if count > 0 else 0.0
        hit_rate_pct = round(hit_rate * 100.0, 2)
        cache_hits = sum(1 for r in items if bool(r.get("cache_hit")))
        cache_hit_rate = round(cache_hits / count, 6) if count > 0 else 0.0

        latencies = [
            float(r["latency_ms"])
            for r in items
            if isinstance(r.get("latency_ms"), (int, float))
            and not isinstance(r.get("latency_ms"), bool)
            and math.isfinite(float(r["latency_ms"]))
            and float(r["latency_ms"]) >= 0.0
        ]
        avg_latency_ms = round(sum(latencies) / len(latencies), 3) if latencies else 0.0
        before_lat, after_lat, delta_lat = _before_after_delta(latencies)

        costs = [
            float(r["cost_usd"])
            for r in items
            if isinstance(r.get("cost_usd"), (int, float))
            and not isinstance(r.get("cost_usd"), bool)
            and math.isfinite(float(r["cost_usd"]))
            and float(r["cost_usd"]) >= 0.0
        ]
        total_cost_usd = round(sum(costs), 9)
        cost_per_task_usd: float | None = (
            round(sum(costs) / len(costs), 9) if costs else None
        )
        before_cost, after_cost, delta_cost = _before_after_delta(costs)

        if count > 0:
            eff_cost = cost_per_task_usd if cost_per_task_usd is not None else 0.0
            latency_factor = 1.0 / (1.0 + avg_latency_ms / 100.0)
            cost_factor = 1.0 / (1.0 + eff_cost * 1000.0)
            roi_score = round(max(0.001, hit_rate * latency_factor * cost_factor), 6)
            evidence_level = "live_verified"
        else:
            roi_score = 0.0
            evidence_level = "unmeasured"

        raw_scores[tier_name] = roi_score
        tiers_report[tier_name] = {
            "count": count,
            "hits": hits,
            "hit_rate": hit_rate,
            "hit_rate_pct": hit_rate_pct,
            "cache_hits": cache_hits,
            "cache_hit_rate": cache_hit_rate,
            "avg_latency_ms": avg_latency_ms,
            "cost_per_task_usd": cost_per_task_usd,
            "total_cost_usd": total_cost_usd,
            "before_latency_ms": before_lat,
            "after_latency_ms": after_lat,
            "delta_latency_ms": delta_lat,
            "before_cost_usd": before_cost,
            "after_cost_usd": after_cost,
            "delta_cost_usd": delta_cost,
            "roi_score": roi_score,
            "evidence_level": evidence_level,
        }

    total_roi = sum(raw_scores.values())
    if total_roi > 0.0:
        w_s0 = round(raw_scores["s0"] / total_roi, 6)
        w_s1 = round(raw_scores["s1"] / total_roi, 6)
        w_s2 = round(max(0.0, 1.0 - w_s0 - w_s1), 6)
        weights = {"s0": w_s0, "s1": w_s1, "s2": w_s2}
    else:
        weights = {"s0": 0.34, "s1": 0.33, "s2": 0.33}

    return {
        "schema_version": "compounding_routing_weights.v1",
        "tiers": tiers_report,
        "weights": weights,
        "caps": {
            "daily_budget_usd": None,
            "max_tokens": None,
            "auto_provider_routing": True,
        },
        "floor_model": resolve_floor_model(),
        "hosted_jev_model": HOSTED_JEV_MODEL_ID,
        "total_receipts": len(loaded),
    }


def _meter_embedded_openrouter_call(
    resolved_ops: Path,
    *,
    action: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    base_url_custom: bool,
) -> float:
    """Fail-open BudgetLedger + DecisionEffectV1 metering for a successful S2 call."""
    cost_usd: float = 0.0
    receipt_id = f"hook_acc_{uuid.uuid4().hex[:12]}"

    # 1. BudgetLedger metering (fail-open; always close DB handle).
    ledger: Any = None
    try:
        from fractalpus.budget.ledger import (
            DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
            BudgetLedger,
            estimate_openrouter_cost_usd,
        )

        est = estimate_openrouter_cost_usd(input_tokens, output_tokens, model=model)
        cost_usd = float(est) if est is not None else 0.0
        db_path = resolved_ops / "budget_ledger.db"
        ledger = BudgetLedger(db_path)
        handle = ledger.reserve(
            "hook_accelerators",
            DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
            max(cost_usd, 1e-9),
        )
        commit_receipt = ledger.commit(handle.reservation_id, cost_usd)
        if getattr(commit_receipt, "reservation_id", None):
            receipt_id = str(commit_receipt.reservation_id)
    except Exception:  # noqa: BLE001, S110
        pass
    finally:
        if ledger is not None:
            try:
                ledger.close()
            except Exception:  # noqa: BLE001, S110
                pass

    # 2. DecisionContractV1 + DecisionEffectV1 telemetry (fail-open).
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            "fractalpus.intel.hook_accelerators",
            phase=f"intel:{action}",
            invoked=True,
            effective=True,
            provenance="live_execution",
            ops_dir=resolved_ops,
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": "fractalpus.intel.hook_accelerators",
                "identified_consumer": f"hook_accelerators.{action}",
                "activation_mechanism": "embedded_openrouter_s2",
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": "fractalpus.intel.hook_accelerators",
                "claimed_state": "EFFECTIVE",
                "provenance": "live_execution",
                "crash_count": 0,
                "behavioral_delta": {
                    "changed": True,
                    "before": f"raw:{action}",
                    "after": f"s2:{model}:in={input_tokens}:out={output_tokens}",
                    "receipt_id": receipt_id,
                },
            },
            detail={
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": cost_usd,
                "base_url_custom": base_url_custom,
            },
        )
    except Exception:  # noqa: BLE001, S110
        pass
    return cost_usd


def resolve_openrouter_api_key(api_key: str | None = None) -> str:
    """Resolve OpenRouter API key via canonical ``resolve_openrouter_key`` with pytest HKCU guard."""
    if isinstance(api_key, str) and api_key.strip():
        return api_key.strip()
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        return env_key
    env_key_file = os.environ.get("OPENROUTER_API_KEY_FILE", "").strip()
    if env_key_file:
        file_val = _read_key_file(env_key_file)
        if file_val:
            return file_val

    local_cfg: Path | None = None
    try:
        local_cfg = Path.cwd() / ".ops" / "fractalpus.local.json"
    except OSError:
        local_cfg = None

    secrets_cfg: Path | None = None
    try:
        secrets_cfg = Path.home() / ".fractalpus" / "secrets.json"
    except (OSError, RuntimeError):
        secrets_cfg = None

    resolved = resolve_openrouter_key(
        secrets_path=secrets_cfg,
        local_config_path=local_cfg,
        allow_registry_fallback=_allow_hkcu_registry_fallback(),
    )
    token = _extract_key_token(resolved)
    if token:
        return token

    for cfg_path in (local_cfg, secrets_cfg):
        if cfg_path is not None:
            legacy_val = _read_key_from_json(cfg_path)
            if legacy_val:
                return legacy_val
    return ""


def redact_for_egress(text: str) -> str:
    """Redact API keys, tokens, private keys, and user-home paths before any network egress."""
    if not text:
        return ""
    out = text
    try:
        home_str = str(Path.home())
        if home_str and len(home_str) > 3:
            out = out.replace(home_str, "<USER_HOME>")
            posix_home = home_str.replace("\\", "/")
            if posix_home != home_str:
                out = out.replace(posix_home, "<USER_HOME>")
    except (OSError, RuntimeError):
        pass
    for pat in _HOME_PATH_PATTERNS:
        out = pat.sub("<USER_HOME>", out)
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _resolve_default_cache_dir(ops_dir: str | Path | None = None) -> Path | None:
    """Resolve persistent SHA-256 disk cache dir across short-lived hook subprocesses."""
    explicit_ops: Path | None = None
    if ops_dir is not None:
        try:
            cand = Path(ops_dir)
            if cand.is_dir():
                explicit_ops = cand
        except (OSError, TypeError, ValueError):
            pass
    if explicit_ops is None:
        env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
        if env_ops:
            try:
                cand = Path(env_ops)
                if cand.is_dir():
                    explicit_ops = cand
            except (OSError, TypeError, ValueError):
                pass
    if explicit_ops is not None:
        return explicit_ops / "intel_cache" / "hook_accelerators"

    # Hermetic isolation inside pytest unless caller provided ops_dir / cache_dir / opt-in env.
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("FRACTALPUS_ALLOW_GLOBAL_DISK_CACHE_IN_PYTEST", "").strip() != "1"
    ):
        return None

    resolved_ops = _resolve_existing_ops_dir(None)
    if resolved_ops is not None:
        return resolved_ops / "intel_cache" / "hook_accelerators"
    return Path(tempfile.gettempdir()) / "fractalpus_hook_acc_cache"


def _call_embedded_openrouter(
    prompt: str,
    *,
    system_prompt: str,
    api_key: str,
    base_url: str | None = None,
    model: str = DEFAULT_OPENROUTER_MODEL,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ops_dir: str | Path | None = None,
    action: str = "hook_accelerator",
) -> str | None:
    """Invoke embedded OpenRouter via canonical ``OpenRouterClient`` (price-sorted, zero caps)."""
    if not api_key or is_embedded_llm_disabled():
        return None

    resolved_ops = _resolve_existing_ops_dir(ops_dir)
    base_url_custom = bool(base_url)
    endpoint = (
        base_url or os.environ.get("FRACTALPUS_OPENROUTER_URL") or DEFAULT_OPENROUTER_URL
    ).strip()
    routed_model = resolve_floor_model(model)

    # Enforce Bucket-A pre-egress redaction before anything reaches OpenRouterClient.
    redacted_prompt = redact_for_egress(prompt)
    redacted_system = redact_for_egress(system_prompt)

    resolved_cache_dir = _resolve_default_cache_dir(ops_dir)
    cache_path: Path | None = (
        resolved_cache_dir.parent / "intel_cache.sqlite"
        if resolved_cache_dir is not None
        else None
    )
    t0 = time.perf_counter()
    try:
        client = OpenRouterClient(
            api_key=api_key,
            allow_registry_fallback=_allow_hkcu_registry_fallback(),
            endpoint=endpoint,
            default_model=routed_model,
            cache_path=cache_path,
            cache_enabled=cache_path is not None,
            redact_egress=True,
            fail_open=True,
            timeout_seconds=max(0.2, float(timeout_seconds)),
            daily_budget_usd=None,
            auto_provider_routing=True,
            circuit_registry=_CIRCUIT_REGISTRY,
            circuit_name="openrouter_hook_accelerators",
            max_retries=1,
            retry_backoff_s=0.1,
        )
        result = client.ask_text(
            redacted_prompt,
            system=redacted_system,
            model=routed_model,
            temperature=0.1,
            max_tokens=None,
            reasoning=None,
        )
    except Exception:  # noqa: BLE001
        latency_ms = (time.perf_counter() - t0) * 1000.0
        if resolved_ops is not None:
            record_live_tier_receipt(
                tier="s2",
                action=action,
                model=routed_model,
                endpoint=endpoint,
                latency_ms=latency_ms,
                cost_usd=None,
                cache_hit=False,
                success=False,
                ops_dir=resolved_ops,
            )
        return None

    latency_ms = (time.perf_counter() - t0) * 1000.0
    if not result.ok or not isinstance(result.text, str) or not result.text.strip():
        if resolved_ops is not None:
            record_live_tier_receipt(
                tier="s2",
                action=action,
                model=routed_model,
                endpoint=endpoint,
                latency_ms=latency_ms,
                cost_usd=None,
                cache_hit=bool(getattr(result, "cached", False)),
                success=False,
                ops_dir=resolved_ops,
            )
        return None

    txt_out = result.text.strip()
    if resolved_ops is not None:
        in_tok = (
            int(result.input_tokens)
            if isinstance(result.input_tokens, int) and result.input_tokens > 0
            else max(1, len(redacted_prompt) // 4)
        )
        out_tok = (
            int(result.output_tokens)
            if isinstance(result.output_tokens, int) and result.output_tokens > 0
            else max(1, len(txt_out) // 4)
        )
        metered_cost = _meter_embedded_openrouter_call(
            resolved_ops,
            action=action,
            model=routed_model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            base_url_custom=base_url_custom,
        )
        record_live_tier_receipt(
            tier="s2",
            action=action,
            model=routed_model,
            endpoint=endpoint,
            latency_ms=latency_ms,
            cost_usd=metered_cost,
            cache_hit=bool(getattr(result, "cached", False)),
            success=True,
            ops_dir=resolved_ops,
        )
    return txt_out


def _extract_s0_log_signals(raw_text: str) -> dict[str, Any]:
    """Deterministic S0 extraction of root failure, file:line refs, failing targets, and <=8-line digest."""
    redacted = redact_for_egress(raw_text)
    file_line_refs: list[str] = []
    seen_refs: set[str] = set()
    for m in _FILE_LINE_RE.finditer(redacted):
        ref = f"{m.group(1)}:{m.group(2)}" if m.group(1) else f"{m.group(3)}:{m.group(4)}"
        if ref not in seen_refs:
            seen_refs.add(ref)
            file_line_refs.append(ref)
            if len(file_line_refs) >= 8:
                break

    failing_targets: list[str] = []
    seen_targets: set[str] = set()
    for m in _FAILING_TARGET_RE.finditer(redacted):
        tok = m.group(1).strip()
        if tok and tok not in seen_targets:
            seen_targets.add(tok)
            failing_targets.append(tok)
            if len(failing_targets) >= 6:
                break

    lines = [ln.strip() for ln in redacted.splitlines() if ln.strip()]
    error_lines = [ln[:200] for ln in lines if _ROOT_FAILURE_RE.search(ln)]
    root_failure = error_lines[0] if error_lines else (lines[-1][:200] if lines else "")

    digest_lines: list[str] = []
    for ln in error_lines[:6]:
        if ln not in digest_lines:
            digest_lines.append(ln)
    if len(digest_lines) < 4:
        for ln in lines[-4:]:
            clipped = ln[:200]
            if clipped not in digest_lines:
                digest_lines.append(clipped)
            if len(digest_lines) >= 8:
                break
    digest_lines = digest_lines[:8]
    return {
        "root_failure": root_failure,
        "file_line_refs": file_line_refs,
        "failing_targets": failing_targets,
        "lines": digest_lines,
        "digest": "\n".join(digest_lines),
    }


def summarize_spooled_output(
    raw_text: str,
    *,
    spool_path: str | Path | None = None,
    threshold_bytes: int = DEFAULT_SPOOL_THRESHOLD_BYTES,
    cache_dir: str | Path | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str = DEFAULT_OPENROUTER_MODEL,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    enabled: bool = True,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Capability 1: Semantic Log Spooler for >8KB tool outputs (fail-open, SHA-256 cached)."""
    if isinstance(threshold_bytes, bool) or not isinstance(threshold_bytes, int) or threshold_bytes < 0:
        raise ValueError(f"threshold_bytes must be a non-negative int, got {threshold_bytes!r}.")
    t_val = _require_non_negative_finite(timeout_seconds, "timeout_seconds")
    if t_val <= 0.0:
        raise ValueError(f"timeout_seconds must be positive, got {timeout_seconds!r}.")
    t0 = time.perf_counter()
    raw_bytes = raw_text.encode("utf-8", errors="replace")
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    spool_str = str(spool_path) if spool_path is not None else ""

    if len(raw_bytes) <= threshold_bytes:
        s0 = _extract_s0_log_signals(raw_text)
        record_live_tier_receipt(
            tier="s0",
            action="summarize_spooled_output",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            success=True,
            cache_hit=False,
            ops_dir=ops_dir,
        )
        return {
            "engine": ENGINE_S0_DETERMINISTIC,
            "sha256": sha256,
            "spool_path": spool_str,
            "original_bytes": len(raw_bytes),
            "below_threshold": True,
            "cache_hit": False,
            "redacted": True,
            **s0,
        }

    # 1. Check in-memory and optional disk SHA-256 cache ($0 repeat cost).
    mem_hit = _SUMMARY_MEM_CACHE.get(sha256)
    if mem_hit is not None:
        out = dict(mem_hit)
        out["cache_hit"] = True
        if spool_str:
            out["spool_path"] = spool_str
        record_live_tier_receipt(
            tier="s0",
            action="summarize_spooled_output",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            success=True,
            cache_hit=True,
            ops_dir=ops_dir,
        )
        return out

    disk_cache_path: Path | None = None
    effective_cache_dir: Path | None
    if cache_dir is None:
        effective_cache_dir = _resolve_default_cache_dir(ops_dir)
    elif isinstance(cache_dir, str) and not cache_dir.strip():
        effective_cache_dir = None
    else:
        effective_cache_dir = Path(cache_dir)

    if effective_cache_dir is not None:
        disk_cache_path = effective_cache_dir / f"{sha256}.semantic.json"
        if disk_cache_path.is_file():
            try:
                cached = json.loads(disk_cache_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and "digest" in cached and "engine" in cached:
                    _SUMMARY_MEM_CACHE[sha256] = dict(cached)
                    out = dict(cached)
                    out["cache_hit"] = True
                    if spool_str:
                        out["spool_path"] = spool_str
                    record_live_tier_receipt(
                        tier="s0",
                        action="summarize_spooled_output",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        success=True,
                        cache_hit=True,
                        ops_dir=ops_dir,
                    )
                    return out
            except (OSError, ValueError, TypeError):
                pass

    s0 = _extract_s0_log_signals(raw_text)
    resolved_key = resolve_openrouter_api_key(api_key)
    history_was_truncated = False
    if enabled and not is_embedded_llm_disabled() and resolved_key:
        redacted_body = redact_for_egress(raw_text)
        redacted_body, history_was_truncated = truncate_preserving_negations(
            redacted_body,
            20000,
            head_chars=10000,
            tail_chars=10000,
            marker="\n...[middle omitted]...\n",
        )
        sys_prompt = (
            "You are a terse engineering log distiller. Extract exact root failure, "
            "file:line references, failing test/command names, and a crisp <=8-line "
            "actionable digest. Output plain text lines only (<=8 lines)."
        )
        llm_text = _call_embedded_openrouter(
            redacted_body,
            system_prompt=sys_prompt,
            api_key=resolved_key,
            base_url=base_url,
            model=model,
            timeout_seconds=timeout_seconds,
            ops_dir=ops_dir,
            action="summarize_spooled_output",
        )
        if llm_text:
            llm_lines = [ln.strip() for ln in llm_text.splitlines() if ln.strip()][:8]
            result = {
                "engine": ENGINE_EMBEDDED_S2,
                "sha256": sha256,
                "spool_path": spool_str,
                "original_bytes": len(raw_bytes),
                "below_threshold": False,
                "cache_hit": False,
                "redacted": True,
                "history_was_truncated": history_was_truncated,
                "root_failure": s0["root_failure"] or (llm_lines[0] if llm_lines else ""),
                "file_line_refs": s0["file_line_refs"],
                "failing_targets": s0["failing_targets"],
                "lines": llm_lines,
                "digest": "\n".join(llm_lines),
            }
            _SUMMARY_MEM_CACHE[sha256] = dict(result)
            if disk_cache_path is not None:
                try:
                    disk_cache_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp_path = disk_cache_path.with_name(
                        f"{disk_cache_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
                    )
                    tmp_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
                    os.replace(tmp_path, disk_cache_path)
                except OSError:
                    pass
            return result

    record_live_tier_receipt(
        tier="s0",
        action="summarize_spooled_output",
        latency_ms=(time.perf_counter() - t0) * 1000.0,
        success=True,
        cache_hit=False,
        ops_dir=ops_dir,
    )
    return {
        "engine": ENGINE_S0_DETERMINISTIC,
        "sha256": sha256,
        "spool_path": spool_str,
        "original_bytes": len(raw_bytes),
        "below_threshold": False,
        "cache_hit": False,
        "redacted": True,
        "history_was_truncated": history_was_truncated,
        **s0,
    }


def _clamp_words(text: str, max_words: int) -> str:
    words = text.split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words])


def synthesize_lane_briefing(
    raw_context: str,
    *,
    max_words: int = 150,
    compact_threshold_words: int = 24,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str = DEFAULT_OPENROUTER_MODEL,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    enabled: bool = True,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Capability 2: L0-L4 Pre-Dispatch Context Synthesizer (<=150 words, fail-open)."""
    if isinstance(max_words, bool) or not isinstance(max_words, int) or max_words <= 0:
        raise ValueError(f"max_words must be a positive int, got {max_words!r}.")
    if isinstance(compact_threshold_words, bool) or not isinstance(compact_threshold_words, int) or compact_threshold_words < 0:
        raise ValueError(
            f"compact_threshold_words must be a non-negative int, got {compact_threshold_words!r}."
        )
    t_val = _require_non_negative_finite(timeout_seconds, "timeout_seconds")
    if t_val <= 0.0:
        raise ValueError(f"timeout_seconds must be positive, got {timeout_seconds!r}.")
    t0 = time.perf_counter()
    cleaned = str(raw_context or "").strip()
    words = cleaned.split()
    if len(words) <= compact_threshold_words:
        record_live_tier_receipt(
            tier="s0",
            action="synthesize_lane_briefing",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            success=True,
            cache_hit=False,
            ops_dir=ops_dir,
        )
        return {
            "briefing": cleaned,
            "engine": ENGINE_S0_COMPACT,
            "word_count": len(words),
            "compressed": False,
        }

    resolved_key = resolve_openrouter_api_key(api_key)
    history_was_truncated = False
    if enabled and not is_embedded_llm_disabled() and resolved_key:
        redacted = redact_for_egress(cleaned)
        redacted, history_was_truncated = truncate_preserving_negations(
            redacted,
            16000,
            head_chars=16000,
            tail_chars=0,
            marker="\n...[truncated]...\n",
        )
        sys_prompt = (
            f"Compress this pre-dispatch engineering context (AST conflict cones, "
            f"Arrival Tablets, PPR memory scars, shift capsule) into a surgical "
            f"<={max_words}-word actionable briefing. Preserve exact file paths, "
            f"risk bands, and hard constraints."
        )
        llm_text = _call_embedded_openrouter(
            redacted,
            system_prompt=sys_prompt,
            api_key=resolved_key,
            base_url=base_url,
            model=model,
            timeout_seconds=timeout_seconds,
            ops_dir=ops_dir,
            action="synthesize_lane_briefing",
        )
        if llm_text:
            clamped = _clamp_words(llm_text, max_words)
            return {
                "briefing": clamped,
                "engine": ENGINE_EMBEDDED_S2,
                "word_count": len(clamped.split()),
                "compressed": True,
                "history_was_truncated": history_was_truncated,
            }

    clamped = _clamp_words(redact_for_egress(cleaned), max_words)
    record_live_tier_receipt(
        tier="s0",
        action="synthesize_lane_briefing",
        latency_ms=(time.perf_counter() - t0) * 1000.0,
        success=True,
        cache_hit=False,
        ops_dir=ops_dir,
    )
    return {
        "briefing": clamped,
        "engine": ENGINE_S0_COMPACT,
        "word_count": len(clamped.split()),
        "compressed": True,
    }


def distill_trace_candidates(
    traces: Sequence[Mapping[str, Any] | str],
    *,
    api_key: str | None = None,
    base_url: str | None = None,
    model: str = DEFAULT_OPENROUTER_MODEL,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    enabled: bool = True,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Capability 3: Read-only Stop/Sleep Trace Semantic Distiller.

    Emits structured candidate ``arrival_tablets`` and parameterized ``smartscripts``
    ready for Stage-4 sleep_engine/octopus_brain consumption (zero disk writes).
    """
    t0 = time.perf_counter()
    sanitized_items: list[str] = []
    trace_seq: Sequence[Any] = () if isinstance(traces, (str, bytes)) else (traces or ())
    for item in trace_seq:
        if isinstance(item, Mapping):
            raw = json.dumps(dict(item), sort_keys=True, ensure_ascii=False, default=str)
        else:
            raw = str(item)
        sanitized = redact_for_egress(raw).strip()
        if sanitized:
            sanitized_items.append(sanitized[:1200])

    resolved_key = resolve_openrouter_api_key(api_key)
    if sanitized_items and enabled and not is_embedded_llm_disabled() and resolved_key:
        sys_prompt = (
            "Distill sanitized session traces into strict JSON with two keys: "
            "'arrival_tablets' (list of {title, lesson, severity}) and "
            "'smartscripts' (list of {id, description, command_template}). "
            "Return JSON only."
        )
        llm_text = _call_embedded_openrouter(
            "\n---\n".join(sanitized_items[:20]),
            system_prompt=sys_prompt,
            api_key=resolved_key,
            base_url=base_url,
            model=model,
            timeout_seconds=timeout_seconds,
            ops_dir=ops_dir,
            action="distill_trace_candidates",
        )
        if llm_text:
            candidate_str = llm_text.strip()
            if candidate_str.startswith("```"):
                candidate_str = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", candidate_str).strip()
            try:
                parsed = json.loads(candidate_str)
                if isinstance(parsed, Mapping):
                    tablets = parsed.get("arrival_tablets")
                    scripts = parsed.get("smartscripts")
                    if isinstance(tablets, list) and isinstance(scripts, list):
                        return {
                            "schema_version": "trace_distill.v1",
                            "engine": ENGINE_EMBEDDED_S2,
                            "read_only": True,
                            "arrival_tablets": [t for t in tablets if isinstance(t, Mapping)],
                            "smartscripts": [s for s in scripts if isinstance(s, Mapping)],
                        }
            except (json.JSONDecodeError, ValueError):
                pass

    # Deterministic S0 candidate extraction (read-only).
    arrival_tablets: list[dict[str, Any]] = []
    smartscripts: list[dict[str, Any]] = []
    for idx, entry in enumerate(sanitized_items[:10], start=1):
        if _ROOT_FAILURE_RE.search(entry):
            arrival_tablets.append(
                {
                    "title": f"trace-scar-{idx}",
                    "lesson": entry.splitlines()[0][:200],
                    "severity": "medium",
                }
            )
        elif any(tok in entry.lower() for tok in ("pytest", "ruff", "cargo", "git ")):
            smartscripts.append(
                {
                    "id": f"candidate-script-{idx}",
                    "description": "Repeated verification/command candidate from trace",
                    "command_template": entry.splitlines()[0][:160],
                }
            )
    record_live_tier_receipt(
        tier="s0",
        action="distill_trace_candidates",
        latency_ms=(time.perf_counter() - t0) * 1000.0,
        success=True,
        cache_hit=False,
        ops_dir=ops_dir,
    )
    return {
        "schema_version": "trace_distill.v1",
        "engine": ENGINE_S0_DETERMINISTIC,
        "read_only": True,
        "arrival_tablets": arrival_tablets,
        "smartscripts": smartscripts,
    }


__all__ = [
    "DEFAULT_OPENROUTER_MODEL",
    "DEFAULT_OPENROUTER_URL",
    "DEFAULT_SPOOL_THRESHOLD_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "ENGINE_EMBEDDED_S2",
    "ENGINE_S0_COMPACT",
    "ENGINE_S0_DETERMINISTIC",
    "compute_compounding_routing_weights",
    "distill_trace_candidates",
    "extract_negations",
    "is_embedded_llm_disabled",
    "load_live_tier_receipts",
    "record_live_tier_receipt",
    "redact_for_egress",
    "resolve_floor_model",
    "resolve_openrouter_api_key",
    "summarize_spooled_output",
    "synthesize_lane_briefing",
    "truncate_preserving_negations",
]
