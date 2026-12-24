"""Empirical routing prior ledger, PILOT-Lite shadow router, and diff risk gate.

Pure Python 3.10+ standard library, zero external dependencies, cross-OS.

Implements the Wave 7F-2 (#123) routing intelligence primitives:
1. Empirical Prior Ledger (``.ops/routing_ledger.jsonl``): append-only JSONL
   recording task features, model tier, first-try pass outcome, steps, and
   token estimates with strict validation and BOM/corrupt-line resilience.
2. PILOT-Lite Shadow Router (``recommend_tier``): deterministic Beta-Binomial
   posterior scoring with feature similarity weighting, cost-efficiency
   tie-breaking, and a minimum sample downgrade guard. Always advisory
   (``shadow_mode: True``).
3. SWE-Verifier-Lite Diff Risk Gate (``score_diff_risk``): selective risk
   classifier calibrated to keep routine-commit escalations below 5% while
   escalating elevated diffs (schemas, config, packaging, org_bus) to ``l2``
   and critical diffs (hooks, auth/secrets/hygiene, AGENTS.md, pcp/levels/*)
   to ``peer_sniper``.
4. Summary API (``summarize_ledger``, ``format_summary_text``) for CLI and
   ``fractalpus metrics --routing``.

Calibration thresholds:
    ROUTINE_MAX_SCORE   < 0.50  (no escalation)
    ELEVATED_THRESHOLD  = 0.50  (escalate to "l2")
    CRITICAL_THRESHOLD  = 0.80  (escalate to "peer_sniper")

CLI usage:
    python -B scripts/routing_bandit.py --self-test
    python -B scripts/routing_bandit.py --summary [--ledger PATH] [--json]
    python -B scripts/routing_bandit.py summary [--ledger PATH] [--summary] [--json]
    python -B scripts/routing_bandit.py record --tier TIER --pass-first-try BOOL
        [--steps N] [--tokens N] [--features-json JSON] [--issue ISSUE]
        [--wave WAVE] [--notes TEXT] [--ledger PATH] [--json]
    python -B scripts/routing_bandit.py recommend --features-json JSON
        [--min-samples N] [--default-tier TIER] [--ledger PATH] [--json]
    python -B scripts/routing_bandit.py score-diff [--files PATH ...]
        [--diff-file PATH] [--diff-lines N] [--json]

Exit codes:
    0  Command succeeded (or --self-test passed).
    1  Self-test failure.
    2  Invalid CLI arguments, invalid JSON/numeric inputs, or missing files.
"""
from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import math
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fractalpus import storage_io as _storage_io  # type: ignore[attr-defined]
except ImportError:  # pragma: no cover
    _storage_io = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------
# Frozen contract constants
# ---------------------------------------------------------------------------

DEFAULT_LEDGER_REL: str = ".ops/routing_ledger.jsonl"

VALID_TIERS: tuple[str, ...] = (
    "l0",
    "l1",
    "l2",
    "l3",
    "worker",
    "subagent",
    "peer_sniper",
)
_VALID_TIERS_SET: frozenset[str] = frozenset(VALID_TIERS)

# Cheapest -> most expensive rank used for cost-efficiency adjustment and
# deterministic tie-breaking.
_TIER_COST_RANK: dict[str, int] = {
    "subagent": 0,
    "worker": 1,
    "l3": 2,
    "l2": 3,
    "l1": 4,
    "l0": 5,
    "peer_sniper": 6,
}

# Default tier-to-model mapping table (v2).
DEFAULT_TIER_MODELS: dict[str, str] = {
    "subagent": "helium-low",
    "worker": "helium-low",
    "l3": "helium-low",
    "l2": "helium-medium",
    "l1": "helium-medium",
    "l0": "helium-medium",
    "peer_sniper": "gpt-6.3-astra",
}


def resolve_tier_model(tier: str, config: Mapping[str, Any] | None = None) -> str:
    """Resolve a routing tier to its configured model name.

    ``config`` may be a direct ``{tier: model}`` mapping or a config dict
    containing a ``"tier_models"`` sub-mapping.
    """
    normalized_tier = _validate_tier(tier)
    overrides: Mapping[str, Any] = {}
    if config is not None:
        nested = config.get("tier_models")
        if isinstance(nested, Mapping):
            overrides = nested
        else:
            overrides = config
    override = overrides.get(normalized_tier)
    if isinstance(override, str) and override.strip():
        return override.strip()
    return DEFAULT_TIER_MODELS[normalized_tier]


# ---------------------------------------------------------------------------
# Engine-level in-memory usage-limit tracker (v2)
# ---------------------------------------------------------------------------


class EngineLimitTracker:
    """Track per-engine 429/quota refusals in memory for the current run."""

    def __init__(self) -> None:
        self._limited_until: dict[str, float] = {}

    def record_limit(self, engine_key: str, retry_after_s: float | None = None) -> None:
        key = str(engine_key).strip().lower()
        if not key:
            raise ValueError("engine_key must be a non-empty string")
        if retry_after_s is None:
            self._limited_until[key] = float("inf")
        else:
            if isinstance(retry_after_s, bool) or not isinstance(retry_after_s, (int, float)):
                raise ValueError("retry_after_s must be a number or None")
            delay = max(0.0, float(retry_after_s))
            self._limited_until[key] = time.monotonic() + delay

    def is_limited(self, engine_key: str) -> bool:
        key = str(engine_key).strip().lower()
        if not key:
            return False
        until = self._limited_until.get(key)
        if until is None:
            return False
        if until == float("inf"):
            return True
        if time.monotonic() >= until:
            del self._limited_until[key]
            return False
        return True

    def reset(self) -> None:
        self._limited_until.clear()


_ENGINE_LIMIT_TRACKER = EngineLimitTracker()


def record_engine_limit(engine_key: str, retry_after_s: float | None = None) -> None:
    """Record a 429/quota refusal for an engine account key."""
    _ENGINE_LIMIT_TRACKER.record_limit(engine_key, retry_after_s=retry_after_s)


def is_engine_limited(engine_key: str) -> bool:
    """Return True if ``engine_key`` is currently marked usage-limited."""
    return _ENGINE_LIMIT_TRACKER.is_limited(engine_key)


def reset_engine_limits() -> None:
    """Clear all recorded engine usage limits."""
    _ENGINE_LIMIT_TRACKER.reset()


def _maybe_run_jev_shadow(
    kind: str,
    payload: Mapping[str, Any],
    *,
    live: bool | None = None,
    transport: Any = None,
) -> dict[str, Any]:
    """Lazily invoke ``jev_adapter`` in fail-safe shadow mode.

    Never raises and never alters the deterministic local routing result.
    Always propagates explicit fallback telemetry: ``jev_invoked``,
    ``jev_status`` (``ok|unavailable|invalid|stale``), and ``fallback_reason``.
    """
    try:
        import jev_adapter  # type: ignore[import-not-found]
    except Exception as exc:
        reason = f"jev_adapter import failed: {exc}"
        return {
            "status": "unavailable",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": reason,
            "reason": reason,
        }

    fn_name = "judge_routing" if kind == "recommend" else "judge_diff_risk"
    fn = getattr(jev_adapter, fn_name, None)
    use_shadow_fallback = False
    if not callable(fn):
        fn = getattr(jev_adapter, "shadow_judge", None)
        use_shadow_fallback = callable(fn)
    if not callable(fn):
        reason = f"jev_adapter.{fn_name} not found"
        return {
            "status": "unavailable",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": reason,
            "reason": reason,
        }

    kwargs: dict[str, Any] = {}
    if use_shadow_fallback:
        kwargs["kind"] = kind
    if live is not None:
        kwargs["live"] = live
    if transport is not None:
        kwargs["transport"] = transport

    try:
        raw = fn(dict(payload), **kwargs) if kwargs else fn(dict(payload))
    except Exception as exc:
        reason = f"jev_adapter error: {exc}"
        return {
            "status": "unavailable",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": reason,
            "reason": reason,
        }

    if not isinstance(raw, Mapping):
        reason = f"expected mapping from jev_adapter, got {type(raw).__name__}"
        return {
            "status": "invalid",
            "jev_invoked": False,
            "jev_status": "invalid",
            "fallback_reason": reason,
            "reason": reason,
        }

    result = dict(raw)
    raw_status = str(result.get("jev_status") or result.get("status") or "ok")
    if raw_status not in ("ok", "unavailable", "invalid", "stale"):
        raw_status = "invalid"
    fallback_reason = result.get("fallback_reason")
    if fallback_reason is None and raw_status != "ok":
        fallback_reason = result.get("reason")
    jev_invoked = bool(result.get("jev_invoked", raw_status == "ok"))

    result["status"] = raw_status
    result["jev_status"] = raw_status
    result["jev_invoked"] = jev_invoked
    result["fallback_reason"] = str(fallback_reason) if fallback_reason is not None else None
    if "reason" not in result:
        result["reason"] = result["fallback_reason"]
    return result


# Risk calibration thresholds (strictly in [0.0, 1.0]).
ELEVATED_THRESHOLD: float = 0.50
CRITICAL_THRESHOLD: float = 0.80
ROUTINE_MAX_SCORE: float = 0.4999

# Default Beta-Binomial uniform prior parameters.
_PRIOR_ALPHA: float = 1.0
_PRIOR_BETA: float = 1.0

# Canonical feature keys and defaults.
_CANONICAL_FEATURE_BOOL_KEYS: tuple[str, ...] = (
    "has_tests",
    "touches_hooks",
    "touches_schemas",
    "touches_auth",
    "touches_contracts",
)
_TOUCH_FLAG_KEYS: tuple[str, ...] = (
    "touches_hooks",
    "touches_schemas",
    "touches_auth",
    "touches_contracts",
)
_CANONICAL_FEATURE_KEYS: frozenset[str] = frozenset({
    "domain",
    "file_count",
    "diff_lines",
    "complexity",
    *_CANONICAL_FEATURE_BOOL_KEYS,
})

# Risk pattern tables (matched against normalized lowercase POSIX paths).
_CRITICAL_KEYWORD_TOKENS: tuple[str, ...] = (
    "auth",
    "token",
    "secret",
    "credential",
    "hygiene",
    "security",
)
_DIFF_TEXT_RISK_PATTERNS: tuple[tuple[str, re.Pattern[str], float], ...] = (
    ("diff:no_verify", re.compile(r"--no-verify\b", re.IGNORECASE), 0.25),
    ("diff:rm_rf", re.compile(r"\brm\s+-rf\b", re.IGNORECASE), 0.25),
    ("diff:eval_or_exec", re.compile(r"\b(?:eval|exec)\s*\("), 0.15),
    ("diff:subprocess", re.compile(r"\bsubprocess\.(?:run|Popen|call|check_output)\b"), 0.10),
    ("diff:secret_assign", re.compile(
        r"\b(?:api_key|private_key|secret_key|password)\s*[:=]\s*['\"][^'\"]{4,}['\"]",
        re.IGNORECASE,
    ), 0.35),
)

_TRUE_STRINGS: frozenset[str] = frozenset({"true", "1", "yes", "y", "on"})
_FALSE_STRINGS: frozenset[str] = frozenset({"false", "0", "no", "n", "off"})


# ---------------------------------------------------------------------------
# Validation & normalization helpers
# ---------------------------------------------------------------------------


def _resolve_ledger_path(ledger_path: str | Path | None) -> Path:
    """Resolve ``None`` to ``DEFAULT_LEDGER_REL`` as a ``Path``."""
    if ledger_path is None:
        return Path(DEFAULT_LEDGER_REL)
    return Path(ledger_path)


def _validate_non_negative_int(value: Any, name: str) -> int:
    """Validate that ``value`` is a strict non-negative integer.

    Rejects booleans, floats (including NaN/Inf), None, and non-int strings.
    """
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative int, got bool ({value!r})")
    if not isinstance(value, int):
        raise ValueError(f"{name} must be a non-negative int, got {type(value).__name__} ({value!r})")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _validate_bool(value: Any, name: str) -> bool:
    """Validate that ``value`` is strictly a ``bool``."""
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool, got {type(value).__name__} ({value!r})")
    return value


def parse_bool_cli(value: str) -> bool:
    """Parse a CLI boolean string (true/false/1/0/yes/no, case-insensitive)."""
    if not isinstance(value, str):
        raise ValueError(f"Expected boolean string, got {type(value).__name__}")
    lowered = value.strip().lower()
    if lowered in _TRUE_STRINGS:
        return True
    if lowered in _FALSE_STRINGS:
        return False
    raise ValueError(f"Invalid boolean value {value!r}; expected true/false/1/0/yes/no")


def _validate_tier(tier: Any) -> str:
    """Validate and normalize a model tier name against ``VALID_TIERS``."""
    if not isinstance(tier, str):
        raise ValueError(f"model_tier must be a string, got {type(tier).__name__}")
    normalized = tier.strip().lower()
    if normalized not in _VALID_TIERS_SET:
        allowed = ", ".join(VALID_TIERS)
        raise ValueError(f"Unknown model_tier {tier!r}; expected one of: {allowed}")
    return normalized


def _validate_finite_scalar(value: Any, key: str) -> str | int | float | bool | None:
    """Validate an extra task_features scalar value, rejecting NaN/Inf/objects."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"task_features[{key!r}] must be finite, got {value!r}")
        return value
    raise ValueError(
        f"task_features[{key!r}] must be a JSON scalar (str/int/float/bool/None), "
        f"got {type(value).__name__}"
    )


def _normalize_features(task_features: Mapping[str, Any] | None) -> dict[str, Any]:
    """Deterministically normalize a ``task_features`` mapping."""
    if task_features is None:
        raw: Mapping[str, Any] = {}
    elif isinstance(task_features, Mapping):
        raw = task_features
    else:
        raise ValueError(f"task_features must be a dict/mapping, got {type(task_features).__name__}")

    domain_raw = raw.get("domain", "general")
    if not isinstance(domain_raw, str):
        raise ValueError(f"task_features['domain'] must be a str, got {type(domain_raw).__name__}")
    domain = domain_raw.strip().lower() or "general"

    complexity_raw = raw.get("complexity", "medium")
    if not isinstance(complexity_raw, str):
        raise ValueError(f"task_features['complexity'] must be a str, got {type(complexity_raw).__name__}")
    complexity = complexity_raw.strip().lower() or "medium"

    file_count = _validate_non_negative_int(raw.get("file_count", 0), "task_features['file_count']")
    diff_lines = _validate_non_negative_int(raw.get("diff_lines", 0), "task_features['diff_lines']")

    normalized: dict[str, Any] = {
        "domain": domain,
        "file_count": file_count,
        "diff_lines": diff_lines,
        "complexity": complexity,
    }
    for key in _CANONICAL_FEATURE_BOOL_KEYS:
        normalized[key] = _validate_bool(raw.get(key, False), f"task_features[{key!r}]")

    for key in sorted(raw.keys(), key=str):
        if key in _CANONICAL_FEATURE_KEYS:
            continue
        if not isinstance(key, str):
            raise ValueError(f"task_features key must be str, got {type(key).__name__}")
        normalized[key] = _validate_finite_scalar(raw[key], key)

    return normalized


def _normalize_path(path: str | Path) -> str:
    """Normalize a path to forward-slash POSIX form without leading ``./``."""
    text = str(path).replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.strip()


def _validate_record_dict(obj: Any) -> dict[str, Any]:
    """Validate and normalize a decoded JSONL ledger record dict."""
    if not isinstance(obj, dict):
        raise ValueError("Record must be a JSON object")

    tier = _validate_tier(obj.get("model_tier"))
    pass_first_try = _validate_bool(obj.get("pass_first_try"), "pass_first_try")
    steps = _validate_non_negative_int(obj.get("steps", 0), "steps")
    token_estimate = _validate_non_negative_int(obj.get("token_estimate", 0), "token_estimate")

    features_raw = obj.get("task_features")
    if not isinstance(features_raw, dict):
        raise ValueError("task_features must be a dict")
    features = _normalize_features(features_raw)

    timestamp = obj.get("timestamp", "")
    if not isinstance(timestamp, str):
        raise ValueError("timestamp must be a string")

    issue = obj.get("issue")
    if issue is not None and (isinstance(issue, bool) or not isinstance(issue, (int, str))):
        raise ValueError("issue must be int, str, or None")

    wave = obj.get("wave")
    if wave is not None and not isinstance(wave, str):
        raise ValueError("wave must be str or None")

    notes = obj.get("notes", "")
    if not isinstance(notes, str):
        raise ValueError("notes must be str")

    return {
        "timestamp": timestamp,
        "task_features": features,
        "model_tier": tier,
        "pass_first_try": pass_first_try,
        "steps": steps,
        "token_estimate": token_estimate,
        "issue": issue,
        "wave": wave,
        "notes": notes,
    }


# ---------------------------------------------------------------------------
# 1. Empirical Prior Ledger
# ---------------------------------------------------------------------------


def record_outcome(
    ledger_path: str | Path | None,
    *,
    task_features: Mapping[str, Any],
    model_tier: str,
    pass_first_try: bool,
    steps: int = 0,
    token_estimate: int = 0,
    issue: int | str | None = None,
    wave: str | None = None,
    notes: str = "",
) -> dict[str, Any]:
    """Validate and append one empirical routing outcome to the JSONL ledger."""
    path = _resolve_ledger_path(ledger_path)

    validated_tier = _validate_tier(model_tier)
    validated_pass = _validate_bool(pass_first_try, "pass_first_try")
    validated_steps = _validate_non_negative_int(steps, "steps")
    validated_tokens = _validate_non_negative_int(token_estimate, "token_estimate")
    normalized_features = _normalize_features(task_features)

    if issue is not None and (isinstance(issue, bool) or not isinstance(issue, (int, str))):
        raise ValueError(f"issue must be int, str, or None, got {type(issue).__name__}")
    if wave is not None and not isinstance(wave, str):
        raise ValueError(f"wave must be str or None, got {type(wave).__name__}")
    if not isinstance(notes, str):
        raise ValueError(f"notes must be str, got {type(notes).__name__}")

    record: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "task_features": normalized_features,
        "model_tier": validated_tier,
        "pass_first_try": validated_pass,
        "steps": validated_steps,
        "token_estimate": validated_tokens,
        "issue": issue,
        "wave": wave,
        "notes": notes,
    }

    line = json.dumps(record, allow_nan=False, sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(path):
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    return record


def read_ledger(ledger_path: str | Path | None) -> tuple[list[dict[str, Any]], int, bool]:
    """Read and validate JSONL records resiliently.

    Returns ``(records, skipped_lines, exists)``. Blank/whitespace-only lines
    are ignored without incrementing ``skipped_lines``. Corrupt, partial,
    non-dict, or schema-invalid lines increment ``skipped_lines``.
    """
    path = _resolve_ledger_path(ledger_path)
    if not path.exists():
        return [], 0, False

    records: list[dict[str, Any]] = []
    skipped_lines = 0

    with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                decoded = json.loads(
                    stripped,
                    parse_constant=_reject_json_constant,
                )
                if isinstance(decoded, dict) and decoded.get("record_type") == "dispatch_outcome":
                    continue
                validated = _validate_record_dict(decoded)
            except (json.JSONDecodeError, ValueError, TypeError):
                skipped_lines += 1
                continue
            records.append(validated)

    return records, skipped_lines, True


def _reject_json_constant(token: str) -> Any:
    """Reject non-standard JSON constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


# ---------------------------------------------------------------------------
# 2. PILOT-Lite Shadow Router
# ---------------------------------------------------------------------------


def _bucket_file_count(count: int) -> int:
    if count <= 1:
        return 0
    if count <= 4:
        return 1
    if count <= 10:
        return 2
    return 3


def _bucket_diff_lines(lines: int) -> int:
    if lines <= 50:
        return 0
    if lines <= 200:
        return 1
    if lines <= 600:
        return 2
    return 3


def _feature_similarity(query: Mapping[str, Any], candidate: Mapping[str, Any]) -> float:
    """Compute deterministic similarity weight in ``[0.05, 1.0]``."""
    score = 0.0

    # Domain match carries strong signal.
    if query.get("domain") == candidate.get("domain"):
        score += 0.35

    # Complexity match.
    if query.get("complexity") == candidate.get("complexity"):
        score += 0.20

    # Risk-relevant touch flags.
    touch_matches = sum(
        1 for key in _TOUCH_FLAG_KEYS if bool(query.get(key)) == bool(candidate.get(key))
    )
    score += 0.28 * (touch_matches / len(_TOUCH_FLAG_KEYS))

    # Test presence flag.
    if bool(query.get("has_tests")) == bool(candidate.get("has_tests")):
        score += 0.05

    # Bucketed file count & diff line proximity.
    fc_dist = abs(
        _bucket_file_count(int(query.get("file_count", 0)))
        - _bucket_file_count(int(candidate.get("file_count", 0)))
    )
    score += max(0.0, 0.06 * (1.0 - fc_dist / 3.0))

    dl_dist = abs(
        _bucket_diff_lines(int(query.get("diff_lines", 0)))
        - _bucket_diff_lines(int(candidate.get("diff_lines", 0)))
    )
    score += max(0.0, 0.06 * (1.0 - dl_dist / 3.0))

    # Penalize mismatch on high-signal touch flags so matched tasks dominate
    # mismatched global history while retaining a tiny smooth floor.
    if query.get("domain") != candidate.get("domain"):
        score *= 0.45
    mismatch_touches = sum(
        1 for key in _TOUCH_FLAG_KEYS if bool(query.get(key)) != bool(candidate.get(key))
    )
    if mismatch_touches > 0:
        score *= max(0.15, 1.0 - 0.25 * mismatch_touches)

    return max(0.05, min(1.0, score))


def recommend_tier(
    ledger_path: str | Path | None,
    task_features: Mapping[str, Any] | None,
    *,
    min_samples: int = 5,
    default_tier: str = "worker",
    use_jev: bool = False,
) -> dict[str, Any]:
    """Deterministically recommend a model tier in shadow mode.

    Uses Beta-Binomial posterior scoring weighted by feature similarity with
    a bounded cost-efficiency adjustment and strict ``min_samples`` downgrade
    guard. Always returns ``shadow_mode: True``.
    """
    validated_min_samples = _validate_non_negative_int(min_samples, "min_samples")
    fallback_tier = _validate_tier(default_tier)
    query_features = _normalize_features(task_features)

    records, _skipped, _exists = read_ledger(ledger_path)

    stats: dict[str, dict[str, float]] = {}
    for tier in VALID_TIERS:
        stats[tier] = {
            "count": 0.0,
            "pass_count": 0.0,
            "w_total": 0.0,
            "w_pass": 0.0,
            "w_steps": 0.0,
            "w_tokens": 0.0,
        }

    for rec in records:
        tier = rec["model_tier"]
        weight = _feature_similarity(query_features, rec["task_features"])
        entry = stats[tier]
        entry["count"] += 1.0
        entry["w_total"] += weight
        entry["w_steps"] += weight * rec["steps"]
        entry["w_tokens"] += weight * rec["token_estimate"]
        if rec["pass_first_try"]:
            entry["pass_count"] += 1.0
            entry["w_pass"] += weight

    tier_scores: dict[str, dict[str, Any]] = {}
    eligible: list[tuple[float, int, int, str]] = []

    for idx, tier in enumerate(VALID_TIERS):
        entry = stats[tier]
        count = int(entry["count"])
        w_total = entry["w_total"]
        w_pass = entry["w_pass"]

        posterior_mean = (_PRIOR_ALPHA + w_pass) / (_PRIOR_ALPHA + _PRIOR_BETA + w_total)
        avg_steps = (entry["w_steps"] / w_total) if w_total > 0.0 else 0.0
        avg_tokens = (entry["w_tokens"] / w_total) if w_total > 0.0 else 0.0

        # Small bounded efficiency penalty so equal/high pass rates prefer
        # faster, lower-cost tiers deterministically.
        step_penalty = min(0.06, (avg_steps / 100.0) * 0.05)
        token_penalty = min(0.04, (avg_tokens / 100_000.0) * 0.04)
        rank_penalty = _TIER_COST_RANK[tier] * 0.002
        adjusted_score = posterior_mean - step_penalty - token_penalty - rank_penalty

        tier_scores[tier] = {
            "count": count,
            "weighted_count": round(w_total, 4),
            "posterior_pass_rate": round(posterior_mean, 4),
            "avg_steps": round(avg_steps, 2),
            "avg_token_estimate": round(avg_tokens, 2),
            "adjusted_score": round(adjusted_score, 4),
            "eligible": count >= validated_min_samples,
        }

        if count >= validated_min_samples:
            # Sort key: highest adjusted_score, then lowest cost rank, then VALID_TIERS order.
            eligible.append((adjusted_score, -_TIER_COST_RANK[tier], -idx, tier))

    total_samples = len(records)
    if not eligible:
        confidence = round(min(0.25, 0.05 * total_samples), 4)
        result: dict[str, Any] = {
            "recommended_tier": fallback_tier,
            "confidence": confidence,
            "sample_count": total_samples,
            "shadow_mode": True,
            "tier_scores": tier_scores,
            "reason": (
                f"Insufficient empirical evidence: no tier has >= {validated_min_samples} samples "
                f"(total_samples={total_samples}); keeping fallback tier '{fallback_tier}'."
            ),
        }
        if use_jev:
            result["jev_shadow"] = _maybe_run_jev_shadow(
                "recommend",
                {"task_features": query_features, "local_result": dict(result)},
            )
        return result

    eligible.sort(reverse=True)
    best_score, _neg_cost, _neg_idx, best_tier = eligible[0]
    best_info = tier_scores[best_tier]

    # Confidence scales smoothly with posterior certainty and sample coverage.
    sample_factor = best_info["count"] / (best_info["count"] + max(1, validated_min_samples))
    margin = 0.0
    if len(eligible) > 1:
        margin = max(0.0, best_score - eligible[1][0])
    confidence = round(
        max(0.0, min(1.0, 0.55 * sample_factor + 0.35 * best_info["posterior_pass_rate"] + 0.10 * min(1.0, margin * 5.0))),
        4,
    )

    result = {
        "recommended_tier": best_tier,
        "confidence": confidence,
        "sample_count": total_samples,
        "shadow_mode": True,
        "tier_scores": tier_scores,
        "reason": (
            f"Selected '{best_tier}' deterministically from {best_info['count']} samples "
            f"(>= min_samples={validated_min_samples}, posterior_pass_rate={best_info['posterior_pass_rate']:.4f}, "
            f"adjusted_score={best_info['adjusted_score']:.4f})."
        ),
    }
    if use_jev:
        result["jev_shadow"] = _maybe_run_jev_shadow(
            "recommend",
            {"task_features": query_features, "local_result": dict(result)},
        )
    return result


# ---------------------------------------------------------------------------
# 3. SWE-Verifier-Lite Diff Risk Gate
# ---------------------------------------------------------------------------


def _count_diff_lines(diff_text: str) -> int:
    """Count added/removed lines in a unified diff, excluding ``+++``/``---`` headers."""
    total = 0
    for line in diff_text.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith(("+", "-")):
            total += 1
    return total


def _is_doc_or_test_path(lower_path: str) -> bool:
    name = lower_path.rsplit("/", 1)[-1]
    if lower_path.startswith("tests/") or "/tests/" in lower_path:
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if name.endswith(".md") and name != "agents.md":
        return True
    return False


def score_diff_risk(
    files: Iterable[str | Path],
    *,
    diff_text: str | None = None,
    diff_lines: int | None = None,
    use_jev: bool = False,
) -> dict[str, Any]:
    """Classify diff risk for selective SWE-Verifier-Lite escalation.

    Calibration target: routine docs/tests/feature edits stay well below
    ``ELEVATED_THRESHOLD`` (0.50); elevated schema/config/packaging/bus edits
    escalate to ``"l2"``; critical hook/auth/security/contract edits escalate
    to ``"peer_sniper"``.
    """
    if diff_lines is not None:
        effective_diff_lines = _validate_non_negative_int(diff_lines, "diff_lines")
    elif diff_text is not None:
        if not isinstance(diff_text, str):
            raise ValueError(f"diff_text must be str or None, got {type(diff_text).__name__}")
        effective_diff_lines = _count_diff_lines(diff_text)
    else:
        effective_diff_lines = 0

    if diff_text is not None and not isinstance(diff_text, str):
        raise ValueError(f"diff_text must be str or None, got {type(diff_text).__name__}")

    if isinstance(files, (str, bytes, Path)):
        raise ValueError("files must be a sequence/iterable of paths, not a single string/Path")

    normalized_files = [_normalize_path(f) for f in files]
    matched_rules: list[str] = []
    seen_rules: set[str] = set()

    def _add_rule(rule: str) -> None:
        if rule not in seen_rules:
            seen_rules.add(rule)
            matched_rules.append(rule)

    has_critical = False
    has_elevated = False
    has_non_doc_file = False

    for path in normalized_files:
        if not path:
            continue
        low = path.lower()
        name = low.rsplit("/", 1)[-1]
        if not _is_doc_or_test_path(low):
            has_non_doc_file = True

        # --- Critical rules (peer_sniper) ---
        if low == "hooks" or low.startswith("hooks/") or "/hooks/" in low:
            _add_rule("critical:hooks")
            has_critical = True

        if name == "agents.md" or low.endswith("/agents.md"):
            _add_rule("critical:agents_contract")
            has_critical = True

        if low == "pcp/levels" or low.startswith("pcp/levels/") or "/pcp/levels/" in low:
            _add_rule("critical:pcp_levels_contract")
            has_critical = True

        for token in _CRITICAL_KEYWORD_TOKENS:
            if fnmatch.fnmatchcase(low, f"*{token}*"):
                _add_rule(f"critical:keyword_{token}")
                has_critical = True

        # --- Elevated rules (l2) ---
        if fnmatch.fnmatchcase(low, "*schema*"):
            _add_rule("elevated:schema")
            has_elevated = True

        if name == "fractalpus.config.json":
            _add_rule("elevated:fractalpus_config")
            has_elevated = True

        if name == "pyproject.toml":
            _add_rule("elevated:pyproject_toml")
            has_elevated = True

        if name == "org_bus.py":
            _add_rule("elevated:org_bus")
            has_elevated = True

    # Bounded diff-size signal (never escalates routine commits by itself).
    size_score = 0.0
    if effective_diff_lines >= 2000:
        size_score = 0.15
    elif effective_diff_lines >= 800:
        size_score = 0.10
    elif effective_diff_lines >= 300:
        size_score = 0.05
    elif effective_diff_lines >= 50:
        size_score = 0.02

    # Optional diff_text heuristic (bounded; avoids noisy false positives on docs).
    diff_signal = 0.0
    if diff_text:
        added_lines = [
            line[1:]
            for line in diff_text.splitlines()
            if line.startswith("+") and not line.startswith("+++")
        ]
        added_blob = "\n".join(added_lines) if added_lines else diff_text
        for rule_name, pattern, weight in _DIFF_TEXT_RISK_PATTERNS:
            if pattern.search(added_blob):
                effective_weight = weight if (has_non_doc_file or not normalized_files) else weight * 0.4
                diff_signal += effective_weight
                _add_rule(rule_name)
        diff_signal = min(0.60, diff_signal)

    # Combine calibrated score.
    if has_critical:
        base_score = 0.85
        raw_score = base_score + min(0.10, size_score * 0.5) + min(0.05, diff_signal * 0.25)
    elif has_elevated:
        base_score = 0.58
        raw_score = base_score + min(0.12, size_score * 0.6) + min(0.15, diff_signal * 0.5)
    else:
        base_score = 0.08 if has_non_doc_file else 0.03
        raw_score = base_score + size_score + min(0.30, diff_signal)
        if not has_non_doc_file:
            raw_score = min(raw_score, ROUTINE_MAX_SCORE)

    risk_score = round(max(0.0, min(1.0, raw_score)), 4)

    if risk_score >= CRITICAL_THRESHOLD or has_critical:
        escalate = True
        escalation_target: str | None = "peer_sniper"
        reason = f"Critical risk detected ({', '.join(matched_rules)}); escalate to peer_sniper."
    elif risk_score >= ELEVATED_THRESHOLD or has_elevated:
        escalate = True
        escalation_target = "l2"
        reason = f"Elevated risk detected ({', '.join(matched_rules)}); escalate to l2."
    else:
        escalate = False
        escalation_target = None
        if matched_rules:
            reason = (
                f"Low routine risk (score={risk_score:.4f} < {ELEVATED_THRESHOLD:.2f}; "
                f"signals: {', '.join(matched_rules)})."
            )
        else:
            reason = f"Routine low-risk diff (score={risk_score:.4f} < {ELEVATED_THRESHOLD:.2f}); no escalation."

    result: dict[str, Any] = {
        "risk_score": risk_score,
        "escalate": escalate,
        "escalation_target": escalation_target,
        "matched_rules": matched_rules,
        "reason": reason,
    }
    if use_jev:
        result["jev_shadow"] = _maybe_run_jev_shadow(
            "score-diff",
            {
                "files": normalized_files,
                "diff_lines": effective_diff_lines,
                "local_result": dict(result),
            },
        )
    return result


# ---------------------------------------------------------------------------
# 4. Summary API (Frozen Contract for #124)
# ---------------------------------------------------------------------------


def summarize_ledger(ledger_path: str | Path | None) -> dict[str, Any]:
    """Summarize empirical routing outcomes for CLI and ``metrics --routing``."""
    path = _resolve_ledger_path(ledger_path)
    records, skipped_lines, exists = read_ledger(path)

    valid_records = len(records)
    total_records = valid_records + skipped_lines

    if valid_records == 0:
        return {
            "ledger_path": str(path),
            "exists": exists,
            "total_records": total_records,
            "valid_records": 0,
            "skipped_lines": skipped_lines,
            "overall_pass_first_try_rate": 0.0,
            "avg_steps": 0.0,
            "avg_token_estimate": 0.0,
            "by_tier": {},
        }

    total_passes = sum(1 for r in records if r["pass_first_try"])
    total_steps = sum(r["steps"] for r in records)
    total_tokens = sum(r["token_estimate"] for r in records)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        grouped.setdefault(rec["model_tier"], []).append(rec)

    by_tier: dict[str, dict[str, Any]] = {}
    for tier in VALID_TIERS:
        tier_recs = grouped.get(tier)
        if not tier_recs:
            continue
        cnt = len(tier_recs)
        passes = sum(1 for r in tier_recs if r["pass_first_try"])
        steps_sum = sum(r["steps"] for r in tier_recs)
        tokens_sum = sum(r["token_estimate"] for r in tier_recs)
        by_tier[tier] = {
            "count": cnt,
            "pass_first_try_rate": round(passes / cnt, 4),
            "avg_steps": round(steps_sum / cnt, 2),
            "avg_token_estimate": round(tokens_sum / cnt, 2),
        }

    return {
        "ledger_path": str(path),
        "exists": exists,
        "total_records": total_records,
        "valid_records": valid_records,
        "skipped_lines": skipped_lines,
        "overall_pass_first_try_rate": round(total_passes / valid_records, 4),
        "avg_steps": round(total_steps / valid_records, 2),
        "avg_token_estimate": round(total_tokens / valid_records, 2),
        "by_tier": by_tier,
    }


def format_summary_text(summary: Mapping[str, Any]) -> str:
    """Format a ``summarize_ledger`` dict into a concise human-readable report."""
    lines = [
        f"Routing Ledger: {summary.get('ledger_path', DEFAULT_LEDGER_REL)}",
        f"Exists: {summary.get('exists', False)}",
        (
            f"Records: valid={summary.get('valid_records', 0)} "
            f"skipped={summary.get('skipped_lines', 0)} "
            f"total={summary.get('total_records', 0)}"
        ),
        (
            f"Overall: pass_first_try_rate={float(summary.get('overall_pass_first_try_rate', 0.0)):.2%} "
            f"avg_steps={float(summary.get('avg_steps', 0.0)):.2f} "
            f"avg_tokens={float(summary.get('avg_token_estimate', 0.0)):.2f}"
        ),
    ]
    by_tier = summary.get("by_tier") or {}
    if by_tier:
        lines.append("By Tier:")
        for tier, info in by_tier.items():
            lines.append(
                f"  - {tier}: count={info.get('count', 0)} "
                f"pass_rate={float(info.get('pass_first_try_rate', 0.0)):.2%} "
                f"avg_steps={float(info.get('avg_steps', 0.0)):.2f} "
                f"avg_tokens={float(info.get('avg_token_estimate', 0.0)):.2f}"
            )
    else:
        lines.append("By Tier: (no valid records)")
    return "\n".join(lines)


def format_compact_summary_text(summary: Mapping[str, Any]) -> str:
    """Render a compact single-line text summary of the routing ledger."""
    by_tier = summary.get("by_tier") or {}
    if by_tier:
        tier_parts = [
            f"{tier}:{info.get('count', 0)}({float(info.get('pass_first_try_rate', 0.0)):.0%})"
            for tier, info in by_tier.items()
        ]
        tiers_str = ",".join(tier_parts)
    else:
        tiers_str = "none"
    return (
        f"Routing Summary: valid={summary.get('valid_records', 0)} "
        f"skipped={summary.get('skipped_records', 0)} "
        f"total={summary.get('total_lines', 0)} "
        f"pass_rate={float(summary.get('overall_pass_first_try_rate', 0.0)):.2%} "
        f"avg_steps={float(summary.get('avg_steps', 0.0)):.2f} "
        f"avg_tokens={float(summary.get('avg_token_estimate', 0.0)):.2f} "
        f"tiers={tiers_str}"
    )


# ---------------------------------------------------------------------------
# 4b. Dispatch Outcome Ledger & Ops Harvester (Shadow Mode)
# ---------------------------------------------------------------------------

_DISPATCH_OUTCOME_CANONICAL_KEYS: frozenset[str] = frozenset({
    "record_type",
    "recorded_utc",
    "mode",
    "slot",
    "level",
    "model",
    "files_count",
    "wall_sec",
    "steps",
    "status",
    "ci_bounces",
    "run_id",
    "conversation_id",
    "owned_files",
    "risk_score",
    "source_path",
})

_TERMINAL_VERIFIED_STATUSES: frozenset[str] = frozenset({
    "completed",
    "complete",
    "passed",
    "success",
    "done",
    "merged",
    "verified",
})

_FAST_GATE_CAP_SEC: float = 90.0
_PROMOTION_GATE_MIN_ROWS: int = 30

_WALL_SEC_FIELDS: tuple[str, ...] = (
    "wall_sec",
    "duration_sec",
    "elapsed_sec",
    "duration_s",
    "total_wall_sec",
    "elapsed_s",
)

_OWNED_FILE_LIST_FIELDS: tuple[str, ...] = (
    "owned_files",
    "files_modified",
    "changed_files",
    "files_changed",
    "owned_files_modified",
    "owned_files_changed",
)


def _validate_non_negative_float(value: Any, name: str) -> float:
    """Validate that ``value`` is a finite non-negative float or int (rejects bool/NaN/Inf)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a non-negative float, got {type(value).__name__} ({value!r})")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if result < 0.0:
        raise ValueError(f"{name} must be >= 0, got {result}")
    return result


def _validate_risk_score(value: Any) -> float | None:
    """Validate that ``risk_score`` is ``None`` or a finite float in ``[0.0, 1.0]``."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"risk_score must be a finite float in [0.0, 1.0] or None, got {type(value).__name__}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"risk_score must be finite, got {value!r}")
    if result < 0.0 or result > 1.0:
        raise ValueError(f"risk_score must be in [0.0, 1.0], got {result}")
    return result


def _validate_owned_files(owned_files: Sequence[str] | Iterable[str] | None) -> list[str]:
    """Normalize an iterable of file paths to sorted unique POSIX strings."""
    if owned_files is None:
        return []
    if isinstance(owned_files, (str, bytes, Path)):
        raise ValueError("owned_files must be a sequence/iterable of strings, not a single string/Path")
    seen: set[str] = set()
    normalized: list[str] = []
    for item in owned_files:
        norm = _normalize_path(item)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        normalized.append(norm)
    normalized.sort()
    return normalized


def _parse_iso_utc(raw: Any) -> datetime | None:
    """Safely parse an ISO-8601 UTC timestamp string (``Z`` or offset)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@contextlib.contextmanager
def _file_lock(path: Path, timeout_s: float = 5.0, stale_s: float = 30.0) -> Iterator[None]:
    """Cross-process exclusive lockfile with storage_io delegation and pure-stdlib fallback."""
    if _storage_io is not None and hasattr(_storage_io, "file_lock"):
        with _storage_io.file_lock(path, timeout_s=timeout_s):
            yield
        return
    lock_path = path.with_name(f"{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {time.time():.6f}".encode("utf-8"))
            break
        except FileExistsError:
            try:
                if (time.time() - lock_path.stat().st_mtime) > stale_s:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
            time.sleep(0.01)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def get_discounted_linucb_kernel(
    dim: int = 7,
    alpha: float = 1.0,
    l2_reg: float = 1.0,
    gamma: float = 0.98,
    arms: Sequence[Any] | None = None,
) -> Any:
    """Lazily construct a ``fractalpus.routing_economy.DiscountedLinUCB`` kernel."""
    try:
        from fractalpus.routing_economy import DiscountedLinUCB
    except ImportError:
        try:
            from scripts._sibling_loader import (
                load_sibling_module as _load_sibling_module,
            )
        except ImportError:
            try:
                from _sibling_loader import (  # type: ignore[no-redef]
                    load_sibling_module as _load_sibling_module,
                )
            except ImportError:
                import importlib.util

                _sl_path = Path(__file__).resolve().parent / "_sibling_loader.py"
                _sl_spec = importlib.util.spec_from_file_location("scripts._sibling_loader", _sl_path)
                if _sl_spec is None or _sl_spec.loader is None:
                    raise ImportError(f"Unable to load _sibling_loader from {_sl_path}")
                _sl_mod = importlib.util.module_from_spec(_sl_spec)
                sys.modules.setdefault("scripts._sibling_loader", _sl_mod)
                _sl_spec.loader.exec_module(_sl_mod)
                _load_sibling_module = _sl_mod.load_sibling_module
        _routing_economy_mod = _load_sibling_module(
            "routing_economy",
            base_dir=Path(__file__).resolve().parents[1] / "fractalpus",
            cache_name="fractalpus.routing_economy",
        )
        DiscountedLinUCB = _routing_economy_mod.DiscountedLinUCB
    return DiscountedLinUCB(
        dim=dim,
        alpha=alpha,
        l2_reg=l2_reg,
        gamma=gamma,
        arms=arms,
    )


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via storage_io or temp file + fsync + os.replace."""
    if _storage_io is not None and hasattr(_storage_io, "atomic_write_text"):
        _storage_io.atomic_write_text(path, content)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(path):
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(str(tmp_path), str(path))
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


def _coerce_non_neg_int(value: Any) -> int | None:
    """Return strict non-negative int or ``None``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _coerce_non_neg_float(value: Any) -> float | None:
    """Return finite non-negative float or ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def _extract_str_field(obj: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        val = obj.get(key)
        if isinstance(val, str):
            stripped = val.strip()
            if stripped:
                return stripped
    return ""


def _extract_file_list(obj: Mapping[str, Any]) -> tuple[list[str], bool]:
    """Extract normalized POSIX paths from known list fields in a run artifact."""
    paths: set[str] = set()
    found_list = False
    for key in _OWNED_FILE_LIST_FIELDS:
        val = obj.get(key)
        if isinstance(val, list):
            found_list = True
            for item in val:
                if isinstance(item, str):
                    norm = _normalize_path(item)
                    if norm:
                        paths.add(norm)
    return sorted(paths), found_list


def _validate_dispatch_outcome_dict(obj: Any) -> dict[str, Any]:
    """Validate a decoded ``dispatch_outcome`` JSONL record."""
    if not isinstance(obj, dict):
        raise ValueError("dispatch_outcome record must be a JSON object")
    if obj.get("record_type") != "dispatch_outcome":
        raise ValueError("record_type must be 'dispatch_outcome'")

    slot = obj.get("slot")
    if not isinstance(slot, str) or not slot.strip():
        raise ValueError("slot must be a non-empty string")
    for field in ("level", "model", "status", "mode"):
        if not isinstance(obj.get(field, ""), str):
            raise ValueError(f"{field} must be a string")

    _validate_non_negative_int(obj.get("files_count"), "files_count")
    _validate_non_negative_float(obj.get("wall_sec"), "wall_sec")
    _validate_non_negative_int(obj.get("steps"), "steps")
    _validate_non_negative_int(obj.get("ci_bounces", 0), "ci_bounces")
    _validate_risk_score(obj.get("risk_score"))
    owned_raw = obj.get("owned_files", [])
    if not isinstance(owned_raw, list) or not all(isinstance(p, str) for p in owned_raw):
        raise ValueError("owned_files must be a list of strings")

    return dict(obj)


def record_dispatch_outcome(
    ledger_path: str | Path | None,
    *,
    slot: str,
    level: str,
    model: str,
    files_count: int,
    wall_sec: float,
    steps: int,
    status: str,
    ci_bounces: int = 0,
    run_id: str = "",
    conversation_id: str = "",
    owned_files: Sequence[str] | None = None,
    risk_score: float | None = None,
    mode: str = "shadow",
    source_path: str = "",
    **extra: Any,
) -> dict[str, Any]:
    """Validate and append one ``dispatch_outcome`` row to the JSONL ledger."""
    path = _resolve_ledger_path(ledger_path)

    for name, val in (
        ("slot", slot),
        ("level", level),
        ("model", model),
        ("status", status),
        ("mode", mode),
        ("run_id", run_id),
        ("conversation_id", conversation_id),
        ("source_path", source_path),
    ):
        if not isinstance(val, str):
            raise ValueError(f"{name} must be a str, got {type(val).__name__}")

    clean_slot = slot.strip()
    if not clean_slot:
        raise ValueError("slot must be a non-empty string")

    validated_files_count = _validate_non_negative_int(files_count, "files_count")
    validated_wall_sec = _validate_non_negative_float(wall_sec, "wall_sec")
    validated_steps = _validate_non_negative_int(steps, "steps")
    validated_ci_bounces = _validate_non_negative_int(ci_bounces, "ci_bounces")
    validated_risk = _validate_risk_score(risk_score)
    normalized_owned = _validate_owned_files(owned_files)

    record: dict[str, Any] = {
        "record_type": "dispatch_outcome",
        "recorded_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "mode": mode.strip() or "shadow",
        "slot": clean_slot,
        "level": level.strip(),
        "model": model.strip(),
        "files_count": validated_files_count,
        "wall_sec": round(validated_wall_sec, 4),
        "steps": validated_steps,
        "status": status.strip(),
        "ci_bounces": validated_ci_bounces,
        "run_id": run_id.strip(),
        "conversation_id": conversation_id.strip(),
        "owned_files": normalized_owned,
        "risk_score": validated_risk,
        "source_path": source_path.strip(),
    }

    for key in sorted(extra.keys()):
        if key in _DISPATCH_OUTCOME_CANONICAL_KEYS:
            continue
        record[key] = _validate_finite_scalar(extra[key], key)

    line = json.dumps(record, allow_nan=False, sort_keys=True) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(path):
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())

    return record


def read_dispatch_outcomes(
    ledger_path: str | Path | None,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Read only ``record_type == 'dispatch_outcome'`` rows from the JSONL ledger.

    Legacy routing records and blank lines are skipped cleanly without
    incrementing ``skipped_lines``. Returns ``(outcomes, skipped_lines, exists)``.
    """
    path = _resolve_ledger_path(ledger_path)
    if not path.exists():
        return [], 0, False

    outcomes: list[dict[str, Any]] = []
    skipped_lines = 0

    with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        for raw_line in handle:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                decoded = json.loads(stripped, parse_constant=_reject_json_constant)
            except (json.JSONDecodeError, ValueError, TypeError):
                skipped_lines += 1
                continue
            if not isinstance(decoded, dict):
                skipped_lines += 1
                continue
            if decoded.get("record_type") != "dispatch_outcome":
                continue
            try:
                validated = _validate_dispatch_outcome_dict(decoded)
            except (ValueError, TypeError):
                skipped_lines += 1
                continue
            outcomes.append(validated)

    return outcomes, skipped_lines, True


def _derive_run_id(file_path: Path, runs_root_path: Path) -> str:
    rel = file_path.relative_to(runs_root_path)
    if len(rel.parts) >= 2:
        return rel.parts[0]
    return runs_root_path.name


def _index_manifest_entries(
    obj: Any,
    run_id: str,
    by_cid: dict[str, dict[str, Any]],
    by_run_slot: dict[tuple[str, str], dict[str, Any]],
) -> None:
    """Recursively harvest lane/slot metadata from manifest/registry JSON."""
    if isinstance(obj, list):
        for item in obj:
            _index_manifest_entries(item, run_id, by_cid, by_run_slot)
        return
    if not isinstance(obj, dict):
        return

    slot = _extract_str_field(obj, "slot", "lane", "name")
    cid = _extract_str_field(obj, "conversation_id", "cid")
    level = _extract_str_field(obj, "level", "tier")
    model = _extract_str_field(obj, "model", "effective_model_arg", "requested_model")
    launch_utc = _extract_str_field(obj, "launch_utc", "started_utc", "created_utc")
    status = _extract_str_field(obj, "status")
    owned_files, _found = _extract_file_list(obj)

    if (slot or cid) and (level or model or launch_utc or owned_files or status):
        info = {
            "slot": slot,
            "conversation_id": cid,
            "level": level,
            "model": model,
            "launch_utc": launch_utc,
            "status": status,
            "owned_files": owned_files,
        }
        if cid:
            existing = by_cid.setdefault(cid, {})
            for k, v in info.items():
                if v and not existing.get(k):
                    existing[k] = v
        if slot:
            existing_rs = by_run_slot.setdefault((run_id, slot), {})
            for k, v in info.items():
                if v and not existing_rs.get(k):
                    existing_rs[k] = v

    for val in obj.values():
        if isinstance(val, (dict, list)):
            _index_manifest_entries(val, run_id, by_cid, by_run_slot)


def _merge_outcome_rows(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """Deterministically merge two harvested rows sharing the same dedup key."""
    merged = dict(existing)

    def _is_known_str(val: Any) -> bool:
        return isinstance(val, str) and bool(val.strip()) and val.strip().lower() != "unknown"

    # Prefer DONE.json provenance over manifest_telemetry when merging.
    ex_is_done = merged.get("source_path", "").endswith("DONE.json")
    in_is_done = incoming.get("source_path", "").endswith("DONE.json")
    if in_is_done and not ex_is_done:
        merged["source_path"] = incoming["source_path"]

    # Prefer known status, favoring DONE.json status when available.
    ex_status = merged.get("status", "")
    in_status = incoming.get("status", "")
    if (_is_known_str(in_status) and not _is_known_str(ex_status)) or (in_is_done and not ex_is_done and _is_known_str(in_status)):
        merged["status"] = in_status

    for field in ("level", "model", "launch_utc", "completed_utc"):
        if _is_known_str(incoming.get(field)) and not _is_known_str(merged.get(field)):
            merged[field] = incoming[field]

    # Merge owned files as sorted unique union.
    owned_union = sorted(set(merged.get("owned_files", [])) | set(incoming.get("owned_files", [])))
    merged["owned_files"] = owned_union

    ex_fc_known = bool(merged.get("files_count_known"))
    in_fc_known = bool(incoming.get("files_count_known"))
    ex_fc = int(merged.get("files_count", 0))
    in_fc = int(incoming.get("files_count", 0))
    if in_fc_known and not ex_fc_known:
        merged["files_count"] = max(in_fc, len(owned_union))
        merged["files_count_known"] = True
    elif ex_fc_known and in_fc_known:
        merged["files_count"] = max(ex_fc, in_fc, len(owned_union))
        merged["files_count_known"] = True
    elif owned_union:
        merged["files_count"] = max(ex_fc, len(owned_union))
        merged["files_count_known"] = True

    # Wall time: prefer measured positive duration; never overwrite positive with 0.
    ex_wm = bool(merged.get("wall_sec_measured"))
    in_wm = bool(incoming.get("wall_sec_measured"))
    ex_ws = float(merged.get("wall_sec", 0.0))
    in_ws = float(incoming.get("wall_sec", 0.0))
    if (in_wm and in_ws > 0.0 and not (ex_wm and ex_ws > 0.0)) or (in_wm and not ex_wm):
        merged["wall_sec"] = in_ws
        merged["wall_sec_measured"] = True
    elif ex_wm and in_wm and in_is_done and not ex_is_done and in_ws > 0.0:
        merged["wall_sec"] = in_ws
        merged["wall_sec_measured"] = True

    merged["steps"] = max(int(merged.get("steps", 0)), int(incoming.get("steps", 0)))
    merged["ci_bounces"] = max(int(merged.get("ci_bounces", 0)), int(incoming.get("ci_bounces", 0)))
    return merged


def harvest_ops_outcomes(runs_root: str | Path, ledger_path: str | Path) -> dict[str, Any]:
    """Harvest real ops telemetry under ``runs_root`` into an idempotent shadow ledger.

    Scans ``DONE.json`` and ``manifest_telemetry_*.json`` enriched by
    ``pcp_card.json``, ``l2_registry.json``, and ``MANIFEST_*.json``. Writes a
    deduplicated JSONL shadow ledger atomically to ``ledger_path`` and returns
    an empirical counterfactual replay report (always ``mode: "shadow"``).
    """
    runs_root_path = Path(runs_root)
    if not runs_root_path.is_dir():
        raise ValueError(f"runs_root is not an existing directory: {runs_root}")

    out_ledger = Path(ledger_path)
    files_scanned: dict[str, int] = {
        "done_json": 0,
        "manifest_telemetry": 0,
        "skipped_errors": 0,
    }

    pcp_by_cid: dict[str, dict[str, Any]] = {}
    pcp_by_run_slot: dict[tuple[str, str], dict[str, Any]] = {}
    pcp_by_dir: dict[str, dict[str, Any]] = {}
    manifest_by_cid: dict[str, dict[str, Any]] = {}
    manifest_by_run_slot: dict[tuple[str, str], dict[str, Any]] = {}

    done_files: list[Path] = []
    telemetry_files: list[Path] = []

    all_paths = sorted(
        (p for p in runs_root_path.rglob("*") if p.is_file()),
        key=lambda p: p.relative_to(runs_root_path).as_posix(),
    )

    for path in all_paths:
        name = path.name
        if name == "DONE.json":
            done_files.append(path)
        elif name.startswith("manifest_telemetry_") and name.endswith(".json"):
            telemetry_files.append(path)
        elif name == "pcp_card.json":
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            run_id = _derive_run_id(path, runs_root_path)
            cid = _extract_str_field(data, "conversation_id")
            slot = _extract_str_field(data, "slot")
            if cid:
                pcp_by_cid[cid] = data
            if slot:
                pcp_by_run_slot[(run_id, slot)] = data
            pcp_by_dir[str(path.parent)] = data
        elif name == "l2_registry.json" or (name.startswith("MANIFEST_") and name.endswith(".json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                continue
            run_id = _derive_run_id(path, runs_root_path)
            _index_manifest_entries(data, run_id, manifest_by_cid, manifest_by_run_slot)

    def _enrich(run_id: str, slot: str, cid: str, dir_key: str) -> dict[str, Any]:
        merged_meta: dict[str, Any] = {}
        sources = (
            manifest_by_run_slot.get((run_id, slot)) if slot else None,
            manifest_by_cid.get(cid) if cid else None,
            pcp_by_dir.get(dir_key),
            pcp_by_run_slot.get((run_id, slot)) if slot else None,
            pcp_by_cid.get(cid) if cid else None,
        )
        for src in sources:
            if not isinstance(src, dict):
                continue
            for key in ("slot", "conversation_id", "level", "model", "effective_model_arg", "requested_model", "launch_utc", "retired_utc", "status"):
                val = src.get(key)
                if isinstance(val, str) and val.strip() and not merged_meta.get(key):
                    merged_meta[key] = val.strip()
            src_owned = src.get("owned_files")
            if isinstance(src_owned, list) and src_owned:
                cur = list(merged_meta.get("owned_files", []))
                cur.extend(str(p) for p in src_owned if isinstance(p, str))
                merged_meta["owned_files"] = sorted(set(_normalize_path(p) for p in cur if _normalize_path(p)))
        return merged_meta

    dedup: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _upsert(row: dict[str, Any]) -> None:
        key = (row["run_id"], row["slot"], row["conversation_id"])
        if key in dedup:
            dedup[key] = _merge_outcome_rows(dedup[key], row)
        else:
            dedup[key] = row

    # Parse DONE.json artifacts
    for path in done_files:
        files_scanned["done_json"] += 1
        rel_posix = path.relative_to(runs_root_path).as_posix()
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
            if not isinstance(data, dict):
                files_scanned["skipped_errors"] += 1
                continue
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            files_scanned["skipped_errors"] += 1
            continue

        run_id = _derive_run_id(path, runs_root_path)
        cid = _extract_str_field(data, "conversation_id")
        slot = _extract_str_field(data, "slot", "lane")
        meta = _enrich(run_id, slot, cid, str(path.parent))

        if not slot:
            slot = _extract_str_field(meta, "slot") or path.parent.name or path.stem
        if not cid:
            cid = _extract_str_field(meta, "conversation_id")
        level = _extract_str_field(data, "level") or _extract_str_field(meta, "level") or "unknown"
        model = (
            _extract_str_field(data, "model", "effective_model_arg")
            or _extract_str_field(meta, "model", "effective_model_arg", "requested_model")
            or "unknown"
        )
        status = (_extract_str_field(data, "status") or _extract_str_field(meta, "status") or "unknown").lower()

        owned_files, found_list = _extract_file_list(data)
        if not owned_files and isinstance(meta.get("owned_files"), list):
            owned_files = list(meta["owned_files"])
            if owned_files:
                found_list = True

        explicit_fc = _coerce_non_neg_int(data.get("files_count"))
        if explicit_fc is None:
            explicit_fc = _coerce_non_neg_int(data.get("files_changed"))
        if explicit_fc is not None:
            files_count = max(explicit_fc, len(owned_files))
            files_count_known = True
        elif owned_files:
            files_count = len(owned_files)
            files_count_known = True
        elif found_list:
            files_count = 0
            files_count_known = True
        else:
            files_count = 0
            files_count_known = False

        steps = _coerce_non_neg_int(data.get("steps"))
        if steps is None:
            steps = 0

        ci_bounces = _coerce_non_neg_int(data.get("ci_bounces"))
        if ci_bounces is None:
            ci_bounces = _coerce_non_neg_int(data.get("ci_failed"))
        if ci_bounces is None:
            ci_bounces = 0

        launch_utc = _extract_str_field(data, "launch_utc", "started_utc") or _extract_str_field(meta, "launch_utc")
        completed_utc = _extract_str_field(data, "completed_utc")
        retired_utc = _extract_str_field(data, "retired_utc") or _extract_str_field(meta, "retired_utc")

        wall_sec = 0.0
        wall_sec_measured = False
        for wkey in _WALL_SEC_FIELDS:
            candidate_w = _coerce_non_neg_float(data.get(wkey))
            if candidate_w is not None:
                wall_sec = candidate_w
                wall_sec_measured = True
                break
        if not wall_sec_measured and launch_utc:
            dt_start = _parse_iso_utc(launch_utc)
            dt_end = _parse_iso_utc(completed_utc) or _parse_iso_utc(retired_utc)
            if dt_start is not None and dt_end is not None:
                delta = (dt_end - dt_start).total_seconds()
                if math.isfinite(delta) and delta >= 0.0:
                    wall_sec = delta
                    wall_sec_measured = True

        _upsert({
            "run_id": run_id,
            "slot": slot,
            "conversation_id": cid,
            "level": level.lower() if level != "unknown" else "unknown",
            "model": model,
            "status": status,
            "files_count": files_count,
            "files_count_known": files_count_known,
            "owned_files": owned_files,
            "wall_sec": round(wall_sec, 4),
            "wall_sec_measured": wall_sec_measured,
            "steps": steps,
            "ci_bounces": ci_bounces,
            "launch_utc": launch_utc,
            "completed_utc": completed_utc,
            "source_path": rel_posix,
        })

    # Parse manifest_telemetry_*.json artifacts
    for path in telemetry_files:
        files_scanned["manifest_telemetry"] += 1
        rel_posix = path.relative_to(runs_root_path).as_posix()
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
            if not isinstance(data, dict):
                files_scanned["skipped_errors"] += 1
                continue
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            files_scanned["skipped_errors"] += 1
            continue

        run_id = _derive_run_id(path, runs_root_path)
        conversations = data.get("conversations")
        if not isinstance(conversations, list):
            continue

        for conv in conversations:
            if not isinstance(conv, dict):
                continue
            cid = _extract_str_field(conv, "conversation_id")
            slot = _extract_str_field(conv, "slot")
            meta = _enrich(run_id, slot, cid, str(path.parent))
            if not slot:
                slot = _extract_str_field(meta, "slot") or (cid if cid else path.stem)
            level = _extract_str_field(meta, "level") or "unknown"
            model = _extract_str_field(meta, "model", "effective_model_arg", "requested_model") or "unknown"
            status = (_extract_str_field(meta, "status") or "unknown").lower()
            owned_files = list(meta.get("owned_files", [])) if isinstance(meta.get("owned_files"), list) else []

            steps = _coerce_non_neg_int(conv.get("steps"))
            if steps is None:
                steps = 0

            launch_utc = _extract_str_field(meta, "launch_utc")
            retired_utc = _extract_str_field(meta, "retired_utc")
            wall_sec = 0.0
            wall_sec_measured = False
            if launch_utc and retired_utc:
                dt_start = _parse_iso_utc(launch_utc)
                dt_end = _parse_iso_utc(retired_utc)
                if dt_start is not None and dt_end is not None:
                    delta = (dt_end - dt_start).total_seconds()
                    if math.isfinite(delta) and delta >= 0.0:
                        wall_sec = delta
                        wall_sec_measured = True

            _upsert({
                "run_id": run_id,
                "slot": slot,
                "conversation_id": cid,
                "level": level.lower() if level != "unknown" else "unknown",
                "model": model,
                "status": status,
                "files_count": len(owned_files),
                "files_count_known": bool(owned_files),
                "owned_files": owned_files,
                "wall_sec": round(wall_sec, 4),
                "wall_sec_measured": wall_sec_measured,
                "steps": steps,
                "ci_bounces": 0,
                "launch_utc": launch_utc,
                "completed_utc": "",
                "source_path": rel_posix,
            })

    harvested_at_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    sorted_keys = sorted(dedup.keys())
    rows: list[dict[str, Any]] = []
    jsonl_lines: list[str] = []

    for key in sorted_keys:
        row = dedup[key]
        owned = row.get("owned_files", [])
        risk_info = score_diff_risk(owned) if owned else None
        risk_score = risk_info["risk_score"] if risk_info is not None else None
        row["risk_score"] = risk_score
        row["_risk_escalate"] = bool(risk_info["escalate"]) if risk_info is not None else True
        rows.append(row)

        record: dict[str, Any] = {
            "record_type": "dispatch_outcome",
            "recorded_utc": harvested_at_utc,
            "mode": "shadow",
            "slot": row["slot"],
            "level": row["level"],
            "model": row["model"],
            "files_count": int(row["files_count"]),
            "wall_sec": round(float(row["wall_sec"]), 4),
            "steps": int(row["steps"]),
            "status": row["status"],
            "ci_bounces": int(row["ci_bounces"]),
            "run_id": row["run_id"],
            "conversation_id": row["conversation_id"],
            "owned_files": owned,
            "risk_score": risk_score,
            "source_path": row["source_path"],
            "wall_sec_measured": bool(row["wall_sec_measured"]),
            "files_count_known": bool(row["files_count_known"]),
        }
        if row.get("launch_utc"):
            record["launch_utc"] = row["launch_utc"]
        if row.get("completed_utc"):
            record["completed_utc"] = row["completed_utc"]
        jsonl_lines.append(json.dumps(record, allow_nan=False, sort_keys=True))

    ledger_content = ("\n".join(jsonl_lines) + "\n") if jsonl_lines else ""
    _atomic_write_text(out_ledger, ledger_content)

    # Empirical Counterfactual Replay (ALWAYS shadow mode)
    measured_wall_rows = [r for r in rows if r["wall_sec_measured"] and r["wall_sec"] > 0.0]
    verified_rows = [
        r
        for r in rows
        if r["status"].lower() in _TERMINAL_VERIFIED_STATUSES
        and r["wall_sec_measured"]
        and r["wall_sec"] > 0.0
    ]

    sniper_eligible_count = 0
    observed_total = 0.0
    counterfactual_total = 0.0
    sniper_keys: set[tuple[str, str, str]] = set()

    for r in verified_rows:
        obs_w = float(r["wall_sec"])
        observed_total += obs_w
        is_eligible = (
            bool(r["files_count_known"])
            and 0 < int(r["files_count"]) <= 3
            and bool(r["owned_files"])
            and not bool(r["_risk_escalate"])
        )
        if is_eligible:
            sniper_eligible_count += 1
            sniper_keys.add((r["run_id"], r["slot"], r["conversation_id"]))
            cf_w = min(obs_w, _FAST_GATE_CAP_SEC)
        else:
            cf_w = obs_w
        counterfactual_total += cf_w

    observed_total_wall_sec = round(observed_total, 2)
    counterfactual_total_wall_sec = round(counterfactual_total, 2)
    estimated_time_saved_sec = round(max(0.0, observed_total_wall_sec - counterfactual_total_wall_sec), 2)
    estimated_time_saved_pct = (
        round((estimated_time_saved_sec / observed_total_wall_sec) * 100.0, 2)
        if observed_total_wall_sec > 0.0
        else 0.0
    )

    verified_count = len(verified_rows)
    counterfactual_beats_static = bool(verified_count > 0 and estimated_time_saved_sec > 0.0)
    autonomous_promotion_eligible = bool(
        verified_count >= _PROMOTION_GATE_MIN_ROWS and counterfactual_beats_static
    )

    def _build_breakdown(field: str) -> dict[str, dict[str, Any]]:
        buckets: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            buckets.setdefault(str(r.get(field) or "unknown"), []).append(r)
        out: dict[str, dict[str, Any]] = {}
        for k in sorted(buckets.keys()):
            items = buckets[k]
            v_cnt = sum(
                1
                for i in items
                if i["status"].lower() in _TERMINAL_VERIFIED_STATUSES
                and i["wall_sec_measured"]
                and i["wall_sec"] > 0.0
            )
            m_cnt = sum(1 for i in items if i["wall_sec_measured"] and i["wall_sec"] > 0.0)
            w_sum = round(sum(float(i["wall_sec"]) for i in items if i["wall_sec_measured"] and i["wall_sec"] > 0.0), 2)
            s_avg = round(sum(int(i["steps"]) for i in items) / len(items), 2) if items else 0.0
            sn_cnt = sum(1 for i in items if (i["run_id"], i["slot"], i["conversation_id"]) in sniper_keys)
            out[k] = {
                "count": len(items),
                "verified_rows": v_cnt,
                "measured_wall_rows": m_cnt,
                "total_wall_sec": w_sum,
                "avg_steps": s_avg,
                "sniper_eligible_rows": sn_cnt,
            }
        return out

    return {
        "runs_root": str(runs_root_path),
        "ledger_path": str(out_ledger),
        "harvested_at_utc": harvested_at_utc,
        "files_scanned": files_scanned,
        "total_harvested_rows": len(rows),
        "verified_rows": verified_count,
        "measured_wall_rows": len(measured_wall_rows),
        "sniper_eligible_rows": sniper_eligible_count,
        "observed_total_wall_sec": observed_total_wall_sec,
        "counterfactual_total_wall_sec": counterfactual_total_wall_sec,
        "estimated_time_saved_sec": estimated_time_saved_sec,
        "estimated_time_saved_pct": estimated_time_saved_pct,
        "mode": "shadow",
        "promotion_gate_min_rows": _PROMOTION_GATE_MIN_ROWS,
        "counterfactual_beats_static": counterfactual_beats_static,
        "autonomous_promotion_eligible": autonomous_promotion_eligible,
        "counterfactual_assumptions": {
            "fast_gate_cap_sec": _FAST_GATE_CAP_SEC,
            "sniper_eligibility": (
                "verified terminal status with wall_sec_measured=True and wall_sec>0, "
                "files_count_known=True, 0 < files_count <= 3, non-empty owned_files, "
                "and score_diff_risk(owned_files)['escalate'] is False"
            ),
            "rule": (
                "sniper-eligible rows with wall_sec > fast_gate_cap_sec are capped at "
                "fast_gate_cap_sec; all unknown, unmeasured, >3-file, or escalated rows "
                "remain at their observed wall time"
            ),
            "terminal_verified_statuses": sorted(_TERMINAL_VERIFIED_STATUSES),
        },
        "by_level": _build_breakdown("level"),
        "by_model": _build_breakdown("model"),
    }


# ---------------------------------------------------------------------------
# Built-in self-test
# ---------------------------------------------------------------------------


def _run_self_test() -> int:
    """Run deterministic self-tests inside an isolated temporary directory."""
    try:
        with tempfile.TemporaryDirectory(prefix="routing_bandit_selftest_") as tmp:
            ledger = Path(tmp) / ".ops" / "routing_ledger.jsonl"

            # Missing ledger
            recs, skipped, exists = read_ledger(ledger)
            assert recs == [] and skipped == 0 and exists is False

            # Sparse recommendation respects min_samples=5
            rec_sparse = recommend_tier(ledger, {"domain": "cli"}, min_samples=5, default_tier="worker")
            assert rec_sparse["recommended_tier"] == "worker"
            assert rec_sparse["shadow_mode"] is True

            # Record outcomes and verify empirical preference
            for _ in range(6):
                record_outcome(
                    ledger,
                    task_features={"domain": "cli", "complexity": "low", "file_count": 1},
                    model_tier="worker",
                    pass_first_try=True,
                    steps=10,
                    token_estimate=5000,
                )
            for _ in range(6):
                record_outcome(
                    ledger,
                    task_features={"domain": "cli", "complexity": "low", "file_count": 1},
                    model_tier="l2",
                    pass_first_try=True,
                    steps=80,
                    token_estimate=40000,
                )

            rec_emp = recommend_tier(ledger, {"domain": "cli", "complexity": "low", "file_count": 1})
            assert rec_emp["recommended_tier"] == "worker", rec_emp
            assert rec_emp["shadow_mode"] is True

            # Corrupt line resilience
            with ledger.open("a", encoding="utf-8") as fh:
                fh.write("{corrupt json\n\n[1, 2, 3]\n")
            summary = summarize_ledger(ledger)
            assert summary["valid_records"] == 12
            assert summary["skipped_lines"] == 2
            assert summary["total_records"] == 14

            # Diff risk calibration smoke
            r_low = score_diff_risk(["README.md", "tests/test_demo.py"])
            assert r_low["escalate"] is False and r_low["escalation_target"] is None
            r_elev = score_diff_risk(["fractalpus.config.json"])
            assert r_elev["escalate"] is True and r_elev["escalation_target"] == "l2"
            r_crit = score_diff_risk(["hooks/pre_tool.py"])
            assert r_crit["escalate"] is True and r_crit["escalation_target"] == "peer_sniper"

            # Dispatch outcome recording + legacy read_ledger compatibility
            record_dispatch_outcome(
                ledger,
                slot="l3_demo",
                level="l3",
                model="helium-low",
                files_count=2,
                wall_sec=120.5,
                steps=14,
                status="completed",
                ci_bounces=0,
                run_id="run_test",
                conversation_id="cid_demo",
                owned_files=["docs/guide.md", "tests/test_guide.py"],
                risk_score=0.03,
            )
            legacy_summary = summarize_ledger(ledger)
            assert legacy_summary["valid_records"] == 12
            assert legacy_summary["skipped_lines"] == 2
            dispatches, d_skipped, d_exists = read_dispatch_outcomes(ledger)
            assert d_exists is True and d_skipped == 2 and len(dispatches) == 1, (d_exists, d_skipped, dispatches)
            assert dispatches[0]["slot"] == "l3_demo"

            # Ops harvester: malformed JSON resilience, timestamp delta, dedup, shadow gate
            runs_dir = Path(tmp) / "runs"
            run_a = runs_dir / "run_alpha"
            lane_dir = run_a / "lane_1"
            lane_dir.mkdir(parents=True)
            (lane_dir / "pcp_card.json").write_text(
                json.dumps({
                    "conversation_id": "cid_1",
                    "slot": "l3_alpha",
                    "level": "L3",
                    "model": "helium-low",
                    "launch_utc": "2026-12-01T00:00:00Z",
                }),
                encoding="utf-8",
            )
            (lane_dir / "DONE.json").write_text(
                json.dumps({
                    "conversation_id": "cid_1",
                    "slot": "l3_alpha",
                    "status": "completed",
                    "completed_utc": "2026-12-01T00:03:00Z",
                    "steps": 10,
                    "owned_files": ["docs/a.md", "docs/b.md"],
                }),
                encoding="utf-8",
            )
            (run_a / "manifest_telemetry_cid_1.json").write_text(
                json.dumps({
                    "schema_version": "1.0",
                    "conversations": [{"conversation_id": "cid_1", "steps": 15, "compactions": 0}],
                }),
                encoding="utf-8",
            )
            bad_dir = run_a / "bad"
            bad_dir.mkdir()
            (bad_dir / "DONE.json").write_text("{not valid json", encoding="utf-8")

            shadow_ledger = Path(tmp) / "shadow.jsonl"
            report1 = harvest_ops_outcomes(runs_dir, shadow_ledger)
            report2 = harvest_ops_outcomes(runs_dir, shadow_ledger)
            assert report1["mode"] == "shadow"
            assert report1["files_scanned"]["skipped_errors"] == 1
            assert report1["total_harvested_rows"] == 1
            assert report1["verified_rows"] == 1
            assert report1["sniper_eligible_rows"] == 1
            assert report1["observed_total_wall_sec"] == 180.0
            assert report1["counterfactual_total_wall_sec"] == 90.0
            assert report1["estimated_time_saved_sec"] == 90.0
            assert report1["counterfactual_beats_static"] is True
            assert report1["autonomous_promotion_eligible"] is False
            assert report2["total_harvested_rows"] == 1
            h_rows, h_skip, _ = read_dispatch_outcomes(shadow_ledger)
            assert h_skip == 0 and len(h_rows) == 1 and h_rows[0]["steps"] == 15

        print("PASS: routing_bandit self-test succeeded (ledger, router, risk gate, summary, harvester).")
        return 0
    except AssertionError as exc:
        print(f"FAIL: routing_bandit self-test assertion failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"FAIL: routing_bandit self-test error: {exc}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------------------
# 5. CLI
# ---------------------------------------------------------------------------


def _parse_features_json(raw: str | None) -> dict[str, Any]:
    if raw is None:
        return {}
    decoded = json.loads(raw, parse_constant=_reject_json_constant)
    if not isinstance(decoded, dict):
        raise ValueError("--features-json must decode to a JSON object")
    return decoded


def _parse_int_arg(raw: str, name: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a non-negative integer, got {raw!r}") from exc
    return _validate_non_negative_int(value, name)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="routing_bandit.py",
        description="Empirical routing ledger, PILOT-Lite shadow router, and diff risk gate.",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run built-in assertions in a temporary directory and exit.",
    )
    parser.add_argument(
        "--harvest-runs",
        default=None,
        dest="harvest_runs",
        help="Harvest DONE.json / manifest_telemetry_*.json under this directory into a shadow ledger.",
    )
    parser.add_argument(
        "--ledger",
        default=None,
        help="Path to routing_ledger.jsonl (used with --harvest-runs).",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Optional path to write JSON harvest report atomically.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit a compact one-line ledger summary.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output JSON to stdout (used with --harvest-runs).",
    )

    subparsers = parser.add_subparsers(dest="command")

    # summary
    p_sum = subparsers.add_parser("summary", help="Summarize the empirical routing ledger.")
    p_sum.add_argument("--ledger", default=DEFAULT_LEDGER_REL, help="Path to routing_ledger.jsonl.")
    p_sum.add_argument("--summary", action="store_true", help="Output a compact one-line summary.")
    p_sum.add_argument("--json", action="store_true", help="Output summary as JSON.")

    # record
    p_rec = subparsers.add_parser("record", help="Append one routing outcome record.")
    p_rec.add_argument("--tier", required=True, help=f"Model tier ({', '.join(VALID_TIERS)}).")
    p_rec.add_argument("--pass-first-try", required=True, dest="pass_first_try", help="true/false.")
    p_rec.add_argument("--steps", default="0", help="Non-negative step count.")
    p_rec.add_argument("--tokens", default="0", help="Non-negative token estimate.")
    p_rec.add_argument("--features-json", default="{}", dest="features_json", help="JSON object of task features.")
    p_rec.add_argument("--issue", default=None, help="Optional issue id/number.")
    p_rec.add_argument("--wave", default=None, help="Optional wave label.")
    p_rec.add_argument("--notes", default="", help="Optional free-text notes.")
    p_rec.add_argument("--ledger", default=DEFAULT_LEDGER_REL, help="Path to routing_ledger.jsonl.")
    p_rec.add_argument("--json", action="store_true", help="Output recorded entry as JSON.")

    # recommend
    p_reco = subparsers.add_parser("recommend", help="Recommend a model tier in shadow mode.")
    p_reco.add_argument("--features-json", required=True, dest="features_json", help="JSON object of task features.")
    p_reco.add_argument("--min-samples", default="5", dest="min_samples", help="Minimum samples before recommending.")
    p_reco.add_argument("--default-tier", default="worker", dest="default_tier", help="Fallback tier when sparse.")
    p_reco.add_argument("--ledger", default=DEFAULT_LEDGER_REL, help="Path to routing_ledger.jsonl.")
    p_reco.add_argument("--jev", action="store_true", help="Attach optional Jev shadow judgment if available.")
    p_reco.add_argument("--json", action="store_true", help="Output recommendation as JSON.")

    # score-diff
    p_diff = subparsers.add_parser("score-diff", help="Score diff risk for selective escalation.")
    p_diff.add_argument("--files", nargs="*", default=[], help="Modified file paths.")
    p_diff.add_argument("--diff-file", default=None, dest="diff_file", help="Path to unified diff file.")
    p_diff.add_argument("--diff-lines", default=None, dest="diff_lines", help="Explicit changed line count.")
    p_diff.add_argument("--jev", action="store_true", help="Attach optional Jev shadow judgment if available.")
    p_diff.add_argument("--json", action="store_true", help="Output risk assessment as JSON.")

    # harvest-runs
    p_harv = subparsers.add_parser("harvest-runs", help="Harvest ops runs into an idempotent shadow ledger.")
    p_harv.add_argument("--runs-root", default=None, dest="runs_root", help="Root directory containing run outputs.")
    p_harv.add_argument("--harvest-runs", default=None, dest="harvest_runs", help="Alias for --runs-root.")
    p_harv.add_argument("--ledger", default=DEFAULT_LEDGER_REL, help="Path to output shadow JSONL ledger.")
    p_harv.add_argument("--out", default=None, help="Optional path to write JSON harvest report atomically.")
    p_harv.add_argument("--json", action="store_true", help="Output harvest report as JSON.")

    return parser


def _handle_harvest_runs(runs_root: str, ledger: str | None, out_path: str | None, as_json: bool) -> int:
    target_ledger = ledger if ledger is not None else DEFAULT_LEDGER_REL
    report = harvest_ops_outcomes(runs_root, target_ledger)
    rendered = json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
    if out_path is not None:
        _atomic_write_text(Path(out_path), rendered + "\n")
    if as_json:
        print(rendered)
    else:
        print(
            f"Harvested {report['total_harvested_rows']} rows "
            f"(verified={report['verified_rows']}, sniper_eligible={report['sniper_eligible_rows']}, "
            f"saved={report['estimated_time_saved_sec']}s / {report['estimated_time_saved_pct']}%, "
            f"mode={report['mode']}, promotion_eligible={report['autonomous_promotion_eligible']}) "
            f"-> {report['ledger_path']}"
        )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``scripts/routing_bandit.py``."""
    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    if args.self_test:
        return _run_self_test()

    if args.harvest_runs and not args.command:
        try:
            return _handle_harvest_runs(args.harvest_runs, args.ledger, args.out, bool(args.json))
        except (ValueError, json.JSONDecodeError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if args.summary and not args.command:
        try:
            result = summarize_ledger(args.ledger)
            if args.json:
                print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
            else:
                print(format_compact_summary_text(result))
            return 0
        except (ValueError, json.JSONDecodeError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if not args.command:
        parser.print_help(sys.stderr)
        return 2

    try:
        if args.command == "summary":
            result = summarize_ledger(args.ledger)
            if args.json:
                print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
            elif args.summary:
                print(format_compact_summary_text(result))
            else:
                print(format_summary_text(result))
            return 0

        if args.command == "record":
            features = _parse_features_json(args.features_json)
            passed = parse_bool_cli(args.pass_first_try)
            steps = _parse_int_arg(args.steps, "--steps")
            tokens = _parse_int_arg(args.tokens, "--tokens")
            issue_val: int | str | None = args.issue
            if isinstance(issue_val, str) and issue_val.isdigit():
                issue_val = int(issue_val)
            rec = record_outcome(
                args.ledger,
                task_features=features,
                model_tier=args.tier,
                pass_first_try=passed,
                steps=steps,
                token_estimate=tokens,
                issue=issue_val,
                wave=args.wave,
                notes=args.notes,
            )
            if args.json:
                print(json.dumps(rec, indent=2, sort_keys=True, allow_nan=False))
            else:
                print(
                    f"Recorded tier={rec['model_tier']} pass_first_try={rec['pass_first_try']} "
                    f"steps={rec['steps']} tokens={rec['token_estimate']} -> {args.ledger}"
                )
            return 0

        if args.command == "recommend":
            features = _parse_features_json(args.features_json)
            min_samples = _parse_int_arg(args.min_samples, "--min-samples")
            rec = recommend_tier(
                args.ledger,
                features,
                min_samples=min_samples,
                default_tier=args.default_tier,
                use_jev=bool(args.jev),
            )
            if args.json:
                print(json.dumps(rec, indent=2, sort_keys=True, allow_nan=False))
            else:
                print(
                    f"Recommended: {rec['recommended_tier']} "
                    f"(confidence={rec['confidence']:.4f}, samples={rec['sample_count']}, "
                    f"shadow_mode={rec['shadow_mode']})\nReason: {rec['reason']}"
                )
            return 0

        if args.command == "score-diff":
            diff_text: str | None = None
            if args.diff_file is not None:
                diff_path = Path(args.diff_file)
                if not diff_path.is_file():
                    raise ValueError(f"--diff-file not found: {args.diff_file}")
                diff_text = diff_path.read_text(encoding="utf-8-sig", errors="replace")
            diff_lines_val: int | None = None
            if args.diff_lines is not None:
                diff_lines_val = _parse_int_arg(args.diff_lines, "--diff-lines")
            risk = score_diff_risk(
                args.files,
                diff_text=diff_text,
                diff_lines=diff_lines_val,
                use_jev=bool(args.jev),
            )
            if args.json:
                print(json.dumps(risk, indent=2, sort_keys=True, allow_nan=False))
            else:
                print(
                    f"Risk: score={risk['risk_score']:.4f} escalate={risk['escalate']} "
                    f"target={risk['escalation_target']}\nReason: {risk['reason']}"
                )
            return 0

        if args.command == "harvest-runs":
            runs_root = args.runs_root or args.harvest_runs
            if not runs_root:
                raise ValueError("harvest-runs requires --runs-root or --harvest-runs")
            return _handle_harvest_runs(runs_root, args.ledger, args.out, bool(args.json))

        parser.print_help(sys.stderr)
        return 2
    except (ValueError, json.JSONDecodeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
