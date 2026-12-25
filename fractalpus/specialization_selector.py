"""Specialization selector, calibration metrics, DyLAN importance, and outcome store.

Pure Python 3.10+ stdlib module depending only on ``fractalpus.topology_ledger``
and (optionally) ``fractalpus.storage_io`` with a clean atomic stdlib fallback.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import tempfile
import threading
from typing import Any, Callable, Mapping, Sequence
import uuid

from fractalpus.topology_ledger import (
    LeakageError,
    canonical_json_sha256,
    validate_dispatch_features,
)

# Optional sibling storage_io with clean local stdlib fallback.
_STORAGE_LOCKS_GUARD = threading.Lock()
_STORAGE_LOCKS: dict[str, threading.Lock] = {}


def _get_path_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _STORAGE_LOCKS_GUARD:
        lock = _STORAGE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _STORAGE_LOCKS[key] = lock
        return lock


def _fallback_locked_read_jsonl(path: Path) -> list[dict[str, Any]]:
    target = Path(path)
    lock = _get_path_lock(target)
    with lock:
        if not target.exists():
            return []
        rows: list[dict[str, Any]] = []
        with target.open("r", encoding="utf-8") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Malformed JSON in {target} line {lineno}: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ValueError(
                        f"Expected JSON object in {target} line {lineno}, got {type(parsed).__name__}"
                    )
                rows.append(parsed)
        return rows


def _fallback_locked_append_jsonl(path: Path, record: Mapping[str, Any]) -> Path:
    target = Path(path)
    lock = _get_path_lock(target)
    line = json.dumps(dict(record), sort_keys=True, ensure_ascii=False) + "\n"
    with lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
    return target


def _fallback_locked_rewrite_jsonl(path: Path, records: Sequence[Mapping[str, Any]]) -> Path:
    target = Path(path)
    lock = _get_path_lock(target)
    payload = "".join(
        json.dumps(dict(rec), sort_keys=True, ensure_ascii=False) + "\n" for rec in records
    )
    with lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    return target


try:  # pragma: no cover - optional sibling import
    from fractalpus.storage_io import (
        file_lock as _storage_file_lock,
        locked_append_jsonl as _locked_append_jsonl,
        locked_read_jsonl as _locked_read_jsonl,
        locked_rewrite_jsonl as _locked_rewrite_jsonl,
    )
except ImportError:
    _storage_file_lock = None  # type: ignore[assignment]
    _locked_append_jsonl = _fallback_locked_append_jsonl
    _locked_read_jsonl = _fallback_locked_read_jsonl
    _locked_rewrite_jsonl = _fallback_locked_rewrite_jsonl


def _strict_locked_read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read JSONL rows under cross-process file lock, failing closed on corruption."""
    target = Path(path)
    if _storage_file_lock is None:
        return _fallback_locked_read_jsonl(target)
    if not target.exists():
        return []
    with _storage_file_lock(target):
        if not target.exists():
            return []
        rows: list[dict[str, Any]] = []
        with target.open("r", encoding="utf-8") as fh:
            for lineno, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Malformed JSON in {target} line {lineno}: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ValueError(
                        f"Expected JSON object in {target} line {lineno}, got {type(parsed).__name__}"
                    )
                rows.append(parsed)
        return rows

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_ABSTAIN_THRESHOLD: float = 0.55
DEFAULT_BASELINE_COST_USD: float = 0.05
MAX_RATIONALE_CHARS: int = 400
DEFAULT_STORE_DIR: Path = Path(".ops") / "specialization"

_WILSON_Z_95: float = 1.959963984540054
_STALE_STATUSES: frozenset[str] = frozenset(
    {"superseded", "expired", "deprecated", "inactive", "archived"}
)
_TOKEN_RE = re.compile(r"[a-z0-9]+")

VALID_COST_PROVENANCES: frozenset[str] = frozenset(
    {"hosted_api_receipt", "deterministic_rule", "unmeasured"}
)
# Canonical hosted jev-1.16.0 (TypeSafe Std 2027) pricing & latency constants.
JEV_HOSTED_MODEL_ID: str = "jev-1.16.0"
JEV_PRICING_PROFILE_NAME: str = "TypeSafe Std 2027"
JEV_INPUT_USD_PER_1M_TOKENS: float = 0.042
JEV_INPUT_USD_PER_TOKEN: float = 0.042 / 1_000_000
JEV_OUTPUT_USD_PER_1M_TOKENS: float = 0.0
JEV_OUTPUT_USD_PER_TOKEN: float = 0.0
JEV_TEXT_LATENCY_P50_MS: float = 134.5
JEV_VISION_LATENCY_P50_MS: float = 402.0
JEV_VISION_LATENCY_P95_MS: float = 2037.0
JEV_HOSTED_PROFILE: dict[str, Any] = {
    "model_id": JEV_HOSTED_MODEL_ID,
    "pricing_profile": JEV_PRICING_PROFILE_NAME,
    "input_usd_per_1m_tokens": JEV_INPUT_USD_PER_1M_TOKENS,
    "input_usd_per_token": JEV_INPUT_USD_PER_TOKEN,
    "output_usd_per_1m_tokens": JEV_OUTPUT_USD_PER_1M_TOKENS,
    "output_usd_per_token": JEV_OUTPUT_USD_PER_TOKEN,
    "text_latency_p50_ms": JEV_TEXT_LATENCY_P50_MS,
    "vision_latency_p50_ms": JEV_VISION_LATENCY_P50_MS,
    "vision_latency_p95_ms": JEV_VISION_LATENCY_P95_MS,
    "cost_provenance": "hosted_api_receipt",
}


def estimate_jev_hosted_cost_usd(input_tokens: int, output_tokens: int = 0) -> float:
    """Estimate hosted jev-1.16.0 cost in USD using the TypeSafe Std 2027 profile."""
    return (
        max(0, int(input_tokens)) * JEV_INPUT_USD_PER_TOKEN
        + max(0, int(output_tokens)) * JEV_OUTPUT_USD_PER_TOKEN
    )


_VALID_BANDIT_ALGORITHMS: frozenset[str] = frozenset({"thompson", "ucb", "hybrid"})

_DEFAULT_UNIVERSAL_BANNED: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)
_DEFAULT_CHILD_ONLY_BANNED: tuple[str, ...] = ("carbon", "neon-xhigh")
_DEFAULT_TIER_MODELS: dict[str, str] = {
    "l0": "gemini-4-neon-high",
    "l1": "gemini-helium-high",
    "l2": "gemini-helium-medium",
    "l3": "gemini-helium-medium",
    "l3_subagent": "gemini-helium-low",
    "worker": "gemini-helium-low",
    "subagent": "gemini-helium-low",
    "peer_sniper": "gpt-6.3-astra",
}
_TIER_ALIASES: dict[str, str] = {
    "0": "l0",
    "level0": "l0",
    "level-0": "l0",
    "1": "l1",
    "level1": "l1",
    "level-1": "l1",
    "2": "l2",
    "level2": "l2",
    "level-2": "l2",
    "3": "l3",
    "level3": "l3",
    "level-3": "l3",
    "level_3": "l3",
    "l3-subagent": "l3_subagent",
    "swarm": "worker",
    "swarm_worker": "worker",
    "specialist": "worker",
}

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    if not math.isfinite(value):
        return low
    if value < low:
        return low
    if value > high:
        return high
    return float(value)


def _clamp_rationale(text: str) -> str:
    raw = str(text or "")
    if len(raw) <= MAX_RATIONALE_CHARS:
        return raw
    if MAX_RATIONALE_CHARS <= 3:
        return raw[:MAX_RATIONALE_CHARS]
    return raw[: MAX_RATIONALE_CHARS - 3] + "..."


def _as_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(str(item) for item in value if str(item))
    return (str(value),)


def _as_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if math.isfinite(num) else default


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _tokenize(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if len(tok) >= 2}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _scale_dylan_to_unit(dylan_importance: float) -> float:
    """Smoothly map unbounded/bounded DyLAN importance into [0.0, 1.0] (0.0 -> 0.5)."""
    if not math.isfinite(dylan_importance):
        return 0.5
    return 0.5 + 0.5 * math.tanh(dylan_importance)


def _validate_prob_bool_pairs(pairs: Sequence[tuple[float, bool]]) -> list[tuple[float, bool]]:
    validated: list[tuple[float, bool]] = []
    for idx, item in enumerate(pairs):
        if len(item) != 2:
            raise ValueError(f"Expected (probability, outcome_bool) tuple at index {idx}")
        prob, outcome = item
        if not isinstance(outcome, bool):
            raise TypeError(
                f"Outcome at index {idx} must be a bool, got {type(outcome).__name__} ({outcome!r})"
            )
        if isinstance(prob, bool) or not isinstance(prob, (int, float)):
            raise TypeError(
                f"Probability at index {idx} must be a finite float/int, got {type(prob).__name__}"
            )
        p = float(prob)
        if not math.isfinite(p) or p < 0.0 or p > 1.0:
            raise ValueError(f"Probability at index {idx} must be finite in [0.0, 1.0], got {p!r}")
        validated.append((p, outcome))
    return validated


# ---------------------------------------------------------------------------
# Config-Driven Banned-Model Policy Helpers (pure stdlib, no sys.path hacks)
# ---------------------------------------------------------------------------


def _normalize_tier_key(tier: str) -> str:
    key = str(tier or "").strip().lower()
    if not key:
        return ""
    return _TIER_ALIASES.get(key, key)


def _normalize_cost_provenance(raw: Any, cost_usd: float = 0.0) -> str:
    """Normalize cost provenance honestly; never label hosted API as local/$0."""
    val = str(raw or "").strip().lower()
    if val in VALID_COST_PROVENANCES:
        return val
    if val in ("deterministic", "rule", "local_rule", "offline_rule"):
        return "deterministic_rule"
    if val in ("api_receipt", "receipt", "measured", "billed", "hosted_api"):
        return "hosted_api_receipt"
    if "jev" in val and ("local" in val or "free" in val or "zero" in val):
        return "hosted_api_receipt" if cost_usd > 0.0 else "unmeasured"
    if cost_usd > 0.0:
        return "hosted_api_receipt"
    return "unmeasured"


def _read_json_mapping_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return dict(raw) if isinstance(raw, Mapping) else {}


def _extract_lower_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str):
            cleaned = item.strip().lower()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def _union_lower_lists(base: Sequence[str], extra: Sequence[str]) -> list[str]:
    out: list[str] = []
    for src in (base, extra):
        for item in src:
            cleaned = str(item).strip().lower()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def _normalize_allow_overrides_value(raw: Any) -> list[str] | dict[str, list[str]]:
    if isinstance(raw, (list, tuple)):
        return _extract_lower_str_list(raw)
    if isinstance(raw, Mapping):
        out: dict[str, list[str]] = {}
        for k, v in raw.items():
            key = _normalize_tier_key(str(k))
            if not key:
                continue
            out[key] = _extract_lower_str_list(v)
        return out
    return []


def _normalize_banned_policy_layer(raw: Any) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "mode": "merge",
        "universal_substrings": [],
        "child_only_substrings": [],
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": [],
    }
    if raw is None:
        return empty
    if isinstance(raw, (list, tuple)):
        return {
            "mode": "merge",
            "universal_substrings": _extract_lower_str_list(raw),
            "child_only_substrings": [],
            "unban_substrings": [],
            "child_only_unban_substrings": [],
            "allow_overrides": [],
        }
    if not isinstance(raw, Mapping):
        return empty
    raw_mode = raw.get("mode", "merge")
    mode = str(raw_mode).strip().lower() if isinstance(raw_mode, str) else "merge"
    if mode not in ("merge", "replace"):
        mode = "merge"
    return {
        "mode": mode,
        "universal_substrings": _extract_lower_str_list(raw.get("universal_substrings")),
        "child_only_substrings": _extract_lower_str_list(raw.get("child_only_substrings")),
        "unban_substrings": _extract_lower_str_list(raw.get("unban_substrings")),
        "child_only_unban_substrings": _extract_lower_str_list(
            raw.get("child_only_unban_substrings")
        ),
        "allow_overrides": _normalize_allow_overrides_value(raw.get("allow_overrides")),
    }


def _apply_banned_policy_layer(base_raw: Mapping[str, Any], override_raw: Any) -> dict[str, Any]:
    norm_base = _normalize_banned_policy_layer(base_raw)
    norm_ov = _normalize_banned_policy_layer(override_raw)
    if norm_ov["mode"] == "replace":
        univ = list(norm_ov["universal_substrings"])
        child = list(norm_ov["child_only_substrings"])
        raw_allow = norm_ov["allow_overrides"]
        allow: list[str] | dict[str, list[str]] = (
            {k: list(v) for k, v in raw_allow.items()}
            if isinstance(raw_allow, dict)
            else list(raw_allow)
        )
    else:
        univ = _union_lower_lists(
            norm_base["universal_substrings"], norm_ov["universal_substrings"]
        )
        child = _union_lower_lists(
            norm_base["child_only_substrings"], norm_ov["child_only_substrings"]
        )
        base_allow = norm_base["allow_overrides"]
        ov_allow = norm_ov["allow_overrides"]
        if isinstance(base_allow, dict) and isinstance(ov_allow, dict):
            merged_allow: dict[str, list[str]] = {k: list(v) for k, v in base_allow.items()}
            for k, v in ov_allow.items():
                merged_allow[k] = _union_lower_lists(merged_allow.get(k, []), v)
            allow = merged_allow
        elif isinstance(base_allow, dict) and isinstance(ov_allow, list):
            merged_allow = {k: list(v) for k, v in base_allow.items()}
            if ov_allow:
                merged_allow["*"] = _union_lower_lists(merged_allow.get("*", []), ov_allow)
            allow = merged_allow
        elif isinstance(base_allow, list) and isinstance(ov_allow, dict):
            merged_allow = {k: list(v) for k, v in ov_allow.items()}
            if base_allow:
                merged_allow["*"] = _union_lower_lists(merged_allow.get("*", []), base_allow)
            allow = merged_allow
        else:
            allow = _union_lower_lists(base_allow, ov_allow)

    unban_all = set(norm_ov["unban_substrings"])
    if unban_all:
        univ = [s for s in univ if s not in unban_all]
        child = [s for s in child if s not in unban_all]
    unban_child = set(norm_ov["child_only_unban_substrings"])
    if unban_child:
        child = [s for s in child if s not in unban_child]

    return {
        "mode": norm_ov["mode"],
        "universal_substrings": univ,
        "child_only_substrings": child,
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": allow,
    }


def _resolve_model_alias_from_map(model: str, aliases: Mapping[str, str]) -> str:
    raw = str(model or "").strip()
    if not raw or not aliases:
        return raw
    ci_map = {
        str(k).strip().lower(): str(v).strip()
        for k, v in aliases.items()
        if str(k).strip() and str(v).strip()
    }
    cur = raw
    visited: set[str] = set()
    while True:
        low = cur.lower()
        if low in visited:
            return raw
        visited.add(low)
        nxt = ci_map.get(low)
        if not nxt:
            return cur
        cur = nxt


def _discover_config_layers() -> list[dict[str, Any]]:
    """Read fractalpus.config.json and .ops overrides from cwd or repo root."""
    candidates: list[Path] = []
    cwd = Path.cwd().resolve()
    repo_root: Path | None = None
    for anc in (cwd, *cwd.parents):
        if (anc / ".ops").is_dir() or (anc / ".git").exists() or (
            anc / "fractalpus.config.json"
        ).is_file():
            repo_root = anc
            break
    pkg_root = Path(__file__).resolve().parent.parent

    roots: list[Path] = []
    for root in (pkg_root, repo_root):
        if root is not None and root not in roots:
            roots.append(root)

    for root in roots:
        candidates.append(root / "fractalpus.config.json")
    for root in roots:
        ops = root / ".ops"
        candidates.append(ops / "ORG_CONFIG.json")
        candidates.append(ops / "fractalpus.json")
        candidates.append(ops / "fractalpus.local.json")

    layers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in candidates:
        norm = os.path.normcase(os.path.abspath(str(path)))
        if norm in seen:
            continue
        seen.add(norm)
        data = _read_json_mapping_safe(path)
        if data:
            layers.append(data)
    return layers


def _resolve_effective_banned_policy(
    config: Mapping[str, Any] | None = None,
    *,
    is_child: bool = True,
) -> dict[str, Any]:
    """Internal policy resolver retaining dict-shaped allow_overrides for tier scoping."""
    bm_state: dict[str, Any] = {
        "mode": "merge",
        "universal_substrings": list(_DEFAULT_UNIVERSAL_BANNED),
        "child_only_substrings": list(_DEFAULT_CHILD_ONLY_BANNED),
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": [],
    }
    tier_models: dict[str, str] = dict(_DEFAULT_TIER_MODELS)
    aliases: dict[str, str] = {}

    layers = [dict(config)] if config is not None else _discover_config_layers()
    for layer in layers:
        if "banned_models" in layer and layer["banned_models"] is not None:
            bm_state = _apply_banned_policy_layer(bm_state, layer["banned_models"])
        models_raw = layer.get("models")
        if isinstance(models_raw, Mapping):
            for k, v in models_raw.items():
                if k == "aliases" and isinstance(v, Mapping):
                    for ak, av in v.items():
                        if isinstance(ak, str) and isinstance(av, str):
                            aks, avs = ak.strip(), av.strip()
                            if aks and avs:
                                aliases[aks] = avs
                elif (
                    isinstance(k, str)
                    and isinstance(v, str)
                    and v.strip()
                    and _normalize_tier_key(k) in _DEFAULT_TIER_MODELS
                ):
                    tier_models[_normalize_tier_key(k)] = v.strip()

    if aliases:
        tier_models = {
            k: _resolve_model_alias_from_map(v, aliases) for k, v in tier_models.items()
        }

    univ = tuple(dict.fromkeys(bm_state["universal_substrings"]))
    child_only = tuple(dict.fromkeys(bm_state["child_only_substrings"]))
    effective = tuple(dict.fromkeys(univ + child_only)) if is_child else univ
    raw_allow = bm_state["allow_overrides"]
    if isinstance(raw_allow, dict):
        allow_map: dict[str, tuple[str, ...]] = {
            k: tuple(dict.fromkeys(v)) for k, v in raw_allow.items()
        }
        flat_allow = list(allow_map.get("*", ()))
        if not is_child:
            for item in allow_map.get("l0", ()):
                if item not in flat_allow:
                    flat_allow.append(item)
        allow_tuple = tuple(dict.fromkeys(flat_allow))
    else:
        allow_tuple = tuple(dict.fromkeys(raw_allow))
        allow_map = {"*": allow_tuple} if allow_tuple else {}

    return {
        "banned_substrings": effective,
        "universal_substrings": univ,
        "child_only_substrings": child_only,
        "allow_overrides": allow_tuple,
        "allow_overrides_map": allow_map,
        "tier_models": tier_models,
        "aliases": aliases,
    }


def load_banned_models_from_config(
    config: Mapping[str, Any] | None = None,
    *,
    is_child: bool = True,
) -> dict[str, Any]:
    """Load effective banned-model policy and tier model map from config (no sys.path hacks)."""
    resolved = _resolve_effective_banned_policy(config, is_child=is_child)
    return {
        "banned_substrings": resolved["banned_substrings"],
        "universal_substrings": resolved["universal_substrings"],
        "child_only_substrings": resolved["child_only_substrings"],
        "allow_overrides": resolved["allow_overrides"],
        "tier_models": resolved["tier_models"],
    }


def is_model_or_tier_banned(
    model_or_tier: str,
    banned_substrings: Sequence[str] | None = None,
    *,
    allow_overrides: Sequence[str] = (),
    is_child: bool = True,
    config: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Check whether a model name or tier key is banned fail-closed.

    Checks both the raw input string and any configured tier model (including aliases).
    Honors ``allow_overrides`` (list or dict), ``unban_substrings``,
    ``child_only_unban_substrings``, and universal/child-only bans.
    """
    raw = str(model_or_tier or "").strip()
    if not raw:
        return (False, "")

    resolved = _resolve_effective_banned_policy(config, is_child=is_child)
    tier_models: dict[str, str] = resolved["tier_models"]
    aliases: dict[str, str] = resolved["aliases"]

    raw_low = raw.lower()
    tier_key = _normalize_tier_key(raw)
    mapped_model = tier_models.get(tier_key, "")
    canonical_raw = _resolve_model_alias_from_map(raw, aliases)
    canonical_mapped = _resolve_model_alias_from_map(mapped_model, aliases) if mapped_model else ""

    if banned_substrings is None:
        active_bans = tuple(resolved["banned_substrings"])
    else:
        active_bans = tuple(
            dict.fromkeys(
                str(s).strip().lower() for s in banned_substrings if str(s).strip()
            )
        )

    if not active_bans:
        return (False, "")

    allow_map: dict[str, tuple[str, ...]] = resolved["allow_overrides_map"]
    allow_set: set[str] = set(allow_map.get("*", ()))
    if tier_key in tier_models and tier_key in allow_map:
        allow_set.update(allow_map[tier_key])
    if not is_child and "l0" in allow_map:
        allow_set.update(allow_map["l0"])

    if isinstance(allow_overrides, Mapping):
        for item in _extract_lower_str_list(allow_overrides.get("*")):
            allow_set.add(item)
        if tier_key in tier_models:
            for item in _extract_lower_str_list(allow_overrides.get(tier_key)):
                allow_set.add(item)
        if not is_child:
            for item in _extract_lower_str_list(allow_overrides.get("l0")):
                allow_set.add(item)
    else:
        for item in allow_overrides:
            cleaned = str(item).strip().lower()
            if cleaned:
                allow_set.add(cleaned)

    check_candidates = [raw_low]
    for cand in (canonical_raw, mapped_model, canonical_mapped):
        cand_low = cand.strip().lower()
        if cand_low and cand_low not in check_candidates:
            check_candidates.append(cand_low)

    if any(c in allow_set for c in check_candidates):
        return (False, "")

    for cand in check_candidates:
        for sub in active_bans:
            if sub in cand:
                if mapped_model and cand == mapped_model.lower() and mapped_model.lower() != raw_low:
                    return (
                        True,
                        f"banned_substring:{sub}:tier={raw},model={mapped_model}",
                    )
                return (True, f"banned_substring:{sub}:model={cand}")
    return (False, "")


# ---------------------------------------------------------------------------
# Frozen Dataclasses (V1 Contracts)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SelectionCandidateV1:
    role: str
    overlay_ids: tuple[str, ...]
    fit_score: float
    prior_outcome_score: float
    dylan_importance: float
    uncertainty: float
    combined_score: float
    eligible: bool
    reject_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "overlay_ids": list(self.overlay_ids),
            "fit_score": float(self.fit_score),
            "prior_outcome_score": float(self.prior_outcome_score),
            "dylan_importance": float(self.dylan_importance),
            "uncertainty": float(self.uncertainty),
            "combined_score": float(self.combined_score),
            "eligible": bool(self.eligible),
            "reject_reason": self.reject_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SelectionCandidateV1:
        return cls(
            role=str(data.get("role", "")),
            overlay_ids=_as_str_tuple(data.get("overlay_ids")),
            fit_score=_as_float(data.get("fit_score"), 0.0),
            prior_outcome_score=_as_float(data.get("prior_outcome_score"), 0.0),
            dylan_importance=_as_float(data.get("dylan_importance"), 0.0),
            uncertainty=_as_float(data.get("uncertainty"), 1.0),
            combined_score=_as_float(data.get("combined_score"), 0.0),
            eligible=bool(data.get("eligible", False)),
            reject_reason=str(data.get("reject_reason", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class SelectionReceiptV1:
    schema_version: str = "1.0"
    receipt_id: str = ""
    outcome_link_id: str = ""
    conversation_id: str = ""
    task_signature: str = ""
    task_family: str = ""
    selection_arm: str = "specialist"
    level: str = "L3"
    candidates: tuple[SelectionCandidateV1, ...] = ()
    chosen_role: str = ""
    chosen_overlay_ids: tuple[str, ...] = ()
    native_agent_type: str = "self"
    confidence: float = 0.0
    abstain_threshold: float = DEFAULT_ABSTAIN_THRESHOLD
    abstained_to_generalist: bool = False
    abstention_reason: str = ""
    rationale: str = ""
    scorer_backend: str = "local_fallback"
    fallback_reason: str = ""
    prompt_version: str = "1.0"
    delivered_prompt_sha256: str = ""
    boundary_check_passed: bool = False
    created_utc: str = ""
    receipt_sha256: str = ""

    def _payload_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "outcome_link_id": self.outcome_link_id,
            "conversation_id": self.conversation_id,
            "task_signature": self.task_signature,
            "task_family": self.task_family,
            "selection_arm": self.selection_arm,
            "level": self.level,
            "candidates": [c.to_dict() for c in self.candidates],
            "chosen_role": self.chosen_role,
            "chosen_overlay_ids": list(self.chosen_overlay_ids),
            "native_agent_type": self.native_agent_type,
            "confidence": float(self.confidence),
            "abstain_threshold": float(self.abstain_threshold),
            "abstained_to_generalist": bool(self.abstained_to_generalist),
            "abstention_reason": self.abstention_reason,
            "rationale": self.rationale,
            "scorer_backend": self.scorer_backend,
            "fallback_reason": self.fallback_reason,
            "prompt_version": self.prompt_version,
            "delivered_prompt_sha256": self.delivered_prompt_sha256,
            "boundary_check_passed": bool(self.boundary_check_passed),
            "created_utc": self.created_utc,
        }

    def __post_init__(self) -> None:
        object.__setattr__(self, "rationale", _clamp_rationale(self.rationale))
        if not self.receipt_sha256:
            object.__setattr__(
                self,
                "receipt_sha256",
                canonical_json_sha256(self._payload_dict()),
            )

    def to_dict(self) -> dict[str, Any]:
        payload = self._payload_dict()
        payload["receipt_sha256"] = self.receipt_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SelectionReceiptV1:
        if not isinstance(data, Mapping) or not data:
            raise ValueError("SelectionReceiptV1.from_dict requires a non-empty mapping")

        str_fields = (
            "schema_version",
            "receipt_id",
            "outcome_link_id",
            "conversation_id",
            "task_signature",
            "task_family",
            "selection_arm",
            "level",
            "chosen_role",
            "native_agent_type",
            "abstention_reason",
            "rationale",
            "scorer_backend",
            "fallback_reason",
            "prompt_version",
            "delivered_prompt_sha256",
            "created_utc",
            "receipt_sha256",
        )
        bool_fields = ("abstained_to_generalist", "boundary_check_passed")
        float_fields = ("confidence", "abstain_threshold")
        seq_fields = ("candidates", "chosen_overlay_ids")
        required_keys = frozenset(str_fields + bool_fields + float_fields + seq_fields)

        missing = required_keys - data.keys()
        if missing:
            raise ValueError(
                f"SelectionReceiptV1 missing required field(s): {sorted(missing)}"
            )
        extra = set(data.keys()) - required_keys
        if extra:
            raise ValueError(
                f"SelectionReceiptV1 contains unknown field(s): {sorted(extra)}"
            )

        if data["schema_version"] != "1.0":
            raise ValueError(
                f"SelectionReceiptV1 unsupported schema_version: {data['schema_version']!r}"
            )

        for key in str_fields:
            if not isinstance(data[key], str):
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be str, got {type(data[key]).__name__}"
                )
        if not data["receipt_sha256"]:
            raise ValueError("SelectionReceiptV1 field 'receipt_sha256' must be non-empty")

        for key in bool_fields:
            if not isinstance(data[key], bool):
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be bool, got {type(data[key]).__name__}"
                )

        parsed_floats: dict[str, float] = {}
        for key in float_fields:
            val = data[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be finite float, got {type(val).__name__}"
                )
            fval = float(val)
            if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be finite in [0.0, 1.0], got {val!r}"
                )
            parsed_floats[key] = fval

        raw_overlay_ids = data["chosen_overlay_ids"]
        if not isinstance(raw_overlay_ids, (list, tuple)) or not all(
            isinstance(x, str) for x in raw_overlay_ids
        ):
            raise ValueError(
                "SelectionReceiptV1 field 'chosen_overlay_ids' must be a list/tuple of str"
            )

        raw_candidates = data["candidates"]
        if not isinstance(raw_candidates, (list, tuple)):
            raise ValueError(
                "SelectionReceiptV1 field 'candidates' must be a list/tuple"
            )
        parsed_candidates = tuple(
            c if isinstance(c, SelectionCandidateV1) else SelectionCandidateV1.from_dict(c)
            for c in raw_candidates
        )

        receipt = cls(
            schema_version=data["schema_version"],
            receipt_id=data["receipt_id"],
            outcome_link_id=data["outcome_link_id"],
            conversation_id=data["conversation_id"],
            task_signature=data["task_signature"],
            task_family=data["task_family"],
            selection_arm=data["selection_arm"],
            level=data["level"],
            candidates=parsed_candidates,
            chosen_role=data["chosen_role"],
            chosen_overlay_ids=tuple(raw_overlay_ids),
            native_agent_type=data["native_agent_type"],
            confidence=parsed_floats["confidence"],
            abstain_threshold=parsed_floats["abstain_threshold"],
            abstained_to_generalist=data["abstained_to_generalist"],
            abstention_reason=data["abstention_reason"],
            rationale=_clamp_rationale(data["rationale"]),
            scorer_backend=data["scorer_backend"],
            fallback_reason=data["fallback_reason"],
            prompt_version=data["prompt_version"],
            delivered_prompt_sha256=data["delivered_prompt_sha256"],
            boundary_check_passed=data["boundary_check_passed"],
            created_utc=data["created_utc"],
            receipt_sha256=data["receipt_sha256"],
        )

        expected_sha = canonical_json_sha256(receipt._payload_dict())
        if data["receipt_sha256"] != expected_sha:
            raise ValueError(
                f"SelectionReceiptV1 receipt_sha256 mismatch: "
                f"got {data['receipt_sha256']!r}, expected {expected_sha!r}"
            )
        return receipt

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


def normalize_task_family(value: Any, *, default: str = "general") -> str:
    """Normalize a task family label, rejecting empty strings and numeric issue IDs."""
    fallback = str(default or "general").strip() or "general"
    raw = str(value or "").strip()
    cleaned = raw.lstrip("#").strip()
    if not cleaned or cleaned.isdigit():
        return fallback
    return cleaned


@dataclass(frozen=True)
class RoleOutcomeEventV1:
    schema_version: str = "1.0"
    event_id: str = ""
    outcome_link_id: str = ""
    receipt_id: str = ""
    conversation_id: str = ""
    role_id: str = ""
    overlay_ids: tuple[str, ...] = ()
    prompt_sha256: str = ""
    task_family: str = "general"
    verified_pass: bool = False
    first_pass_merge: bool = False
    ci_passed: bool = False
    independent_verifier_passed: bool = False
    rework_cycles: float = 0.0
    coordination_overhead_steps: float = 0.0
    token_cost_usd: float = 0.0
    latency_sec: float = 0.0
    predicted_confidence: float = 0.5
    utilized_behavior_verified: bool = True
    recorded_utc: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_family", normalize_task_family(self.task_family))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "outcome_link_id": self.outcome_link_id,
            "receipt_id": self.receipt_id,
            "conversation_id": self.conversation_id,
            "role_id": self.role_id,
            "overlay_ids": list(self.overlay_ids),
            "prompt_sha256": self.prompt_sha256,
            "task_family": self.task_family,
            "verified_pass": bool(self.verified_pass),
            "first_pass_merge": bool(self.first_pass_merge),
            "ci_passed": bool(self.ci_passed),
            "independent_verifier_passed": bool(self.independent_verifier_passed),
            "rework_cycles": float(self.rework_cycles),
            "coordination_overhead_steps": float(self.coordination_overhead_steps),
            "token_cost_usd": float(self.token_cost_usd),
            "latency_sec": float(self.latency_sec),
            "predicted_confidence": float(self.predicted_confidence),
            "utilized_behavior_verified": bool(self.utilized_behavior_verified),
            "recorded_utc": self.recorded_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoleOutcomeEventV1:
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            event_id=str(data.get("event_id", "")),
            outcome_link_id=str(data.get("outcome_link_id", "")),
            receipt_id=str(data.get("receipt_id", "")),
            conversation_id=str(data.get("conversation_id", "")),
            role_id=str(data.get("role_id", "")),
            overlay_ids=_as_str_tuple(data.get("overlay_ids")),
            prompt_sha256=str(data.get("prompt_sha256", "")),
            task_family=normalize_task_family(data.get("task_family", "")),
            verified_pass=bool(data.get("verified_pass", False)),
            first_pass_merge=bool(data.get("first_pass_merge", False)),
            ci_passed=bool(data.get("ci_passed", False)),
            independent_verifier_passed=bool(data.get("independent_verifier_passed", False)),
            rework_cycles=_as_float(data.get("rework_cycles"), 0.0),
            coordination_overhead_steps=_as_float(data.get("coordination_overhead_steps"), 0.0),
            token_cost_usd=_as_float(data.get("token_cost_usd"), 0.0),
            latency_sec=_as_float(data.get("latency_sec"), 0.0),
            predicted_confidence=_as_float(data.get("predicted_confidence"), 0.5),
            utilized_behavior_verified=bool(data.get("utilized_behavior_verified", True)),
            recorded_utc=str(data.get("recorded_utc", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class RoleScorecardV1:
    schema_version: str = "1.0"
    role_id: str = ""
    prompt_sha256: str = ""
    task_family: str = ""
    n_attempts: int = 0
    n_verified: int = 0
    first_pass_merge_rate: float = 0.0
    ci_pass_rate: float = 0.0
    independent_verifier_pass_rate: float = 0.0
    mean_rework_cycles: float = 0.0
    mean_coordination_overhead_steps: float = 0.0
    mean_token_cost: float = 0.0
    mean_latency_sec: float = 0.0
    wilson_ci_low: float = 0.0
    wilson_ci_high: float = 1.0
    brier_score: float = 0.0
    ece_10bin: float = 0.0
    epistemic_uncertainty: float = 1.0
    dylan_importance: float = 0.0
    utilized_behavior_verified: bool = True
    saturation_flagged: bool = False
    updated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "role_id": self.role_id,
            "prompt_sha256": self.prompt_sha256,
            "task_family": self.task_family,
            "n_attempts": int(self.n_attempts),
            "n_verified": int(self.n_verified),
            "first_pass_merge_rate": float(self.first_pass_merge_rate),
            "ci_pass_rate": float(self.ci_pass_rate),
            "independent_verifier_pass_rate": float(self.independent_verifier_pass_rate),
            "mean_rework_cycles": float(self.mean_rework_cycles),
            "mean_coordination_overhead_steps": float(self.mean_coordination_overhead_steps),
            "mean_token_cost": float(self.mean_token_cost),
            "mean_latency_sec": float(self.mean_latency_sec),
            "wilson_ci_low": float(self.wilson_ci_low),
            "wilson_ci_high": float(self.wilson_ci_high),
            "brier_score": float(self.brier_score),
            "ece_10bin": float(self.ece_10bin),
            "epistemic_uncertainty": float(self.epistemic_uncertainty),
            "dylan_importance": float(self.dylan_importance),
            "utilized_behavior_verified": bool(self.utilized_behavior_verified),
            "saturation_flagged": bool(self.saturation_flagged),
            "updated_utc": self.updated_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoleScorecardV1:
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            role_id=str(data.get("role_id", "")),
            prompt_sha256=str(data.get("prompt_sha256", "")),
            task_family=normalize_task_family(data.get("task_family", "")),
            n_attempts=_as_int(data.get("n_attempts"), 0),
            n_verified=_as_int(data.get("n_verified"), 0),
            first_pass_merge_rate=_as_float(data.get("first_pass_merge_rate"), 0.0),
            ci_pass_rate=_as_float(data.get("ci_pass_rate"), 0.0),
            independent_verifier_pass_rate=_as_float(
                data.get("independent_verifier_pass_rate"), 0.0
            ),
            mean_rework_cycles=_as_float(data.get("mean_rework_cycles"), 0.0),
            mean_coordination_overhead_steps=_as_float(
                data.get("mean_coordination_overhead_steps"), 0.0
            ),
            mean_token_cost=_as_float(data.get("mean_token_cost"), 0.0),
            mean_latency_sec=_as_float(data.get("mean_latency_sec"), 0.0),
            wilson_ci_low=_as_float(data.get("wilson_ci_low"), 0.0),
            wilson_ci_high=_as_float(data.get("wilson_ci_high"), 1.0),
            brier_score=_as_float(data.get("brier_score"), 0.0),
            ece_10bin=_as_float(data.get("ece_10bin"), 0.0),
            epistemic_uncertainty=_as_float(data.get("epistemic_uncertainty"), 1.0),
            dylan_importance=_as_float(data.get("dylan_importance"), 0.0),
            utilized_behavior_verified=bool(data.get("utilized_behavior_verified", True)),
            saturation_flagged=bool(data.get("saturation_flagged", False)),
            updated_utc=str(data.get("updated_utc", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class ColdStartPrior:
    """Informative Beta cold-start prior for a role/overlay/tier/family arm."""

    role: str
    overlay_id: str = ""
    model_tier: str = ""
    task_family: str = "*"
    alpha: float = 2.0
    beta: float = 1.0
    expected_cost_usd: float = 0.02
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "overlay_id": self.overlay_id,
            "model_tier": self.model_tier,
            "task_family": self.task_family,
            "alpha": float(self.alpha),
            "beta": float(self.beta),
            "expected_cost_usd": float(self.expected_cost_usd),
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ColdStartPrior:
        alpha = max(1e-6, _as_float(data.get("alpha"), 2.0))
        beta = max(1e-6, _as_float(data.get("beta"), 1.0))
        expected_cost = max(0.0, _as_float(data.get("expected_cost_usd"), 0.02))
        return cls(
            role=str(data.get("role", "")),
            overlay_id=str(data.get("overlay_id", "")),
            model_tier=str(data.get("model_tier", "")),
            task_family=str(data.get("task_family", "*")) or "*",
            alpha=alpha,
            beta=beta,
            expected_cost_usd=expected_cost,
            rationale=_clamp_rationale(str(data.get("rationale", ""))),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class BanditArmStateV1:
    """Persisted Beta-Bernoulli posterior state for a contextual specialization arm."""

    arm_key: str
    role: str
    overlay_ids: tuple[str, ...] = ()
    model_tier: str = ""
    task_family: str = "*"
    alpha: float = 1.0
    beta: float = 1.0
    n_observations: int = 0
    effective_n: float = 0.0
    reward_sum: float = 0.0
    mean_reward: float = 0.5
    mean_cost_usd: float = 0.0
    cost_provenance: str = "unmeasured"
    release_version: str = ""
    updated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_key": self.arm_key,
            "role": self.role,
            "overlay_ids": list(self.overlay_ids),
            "model_tier": self.model_tier,
            "task_family": self.task_family,
            "alpha": float(self.alpha),
            "beta": float(self.beta),
            "n_observations": int(self.n_observations),
            "effective_n": float(self.effective_n),
            "reward_sum": float(self.reward_sum),
            "mean_reward": float(self.mean_reward),
            "mean_cost_usd": float(self.mean_cost_usd),
            "cost_provenance": self.cost_provenance,
            "release_version": self.release_version,
            "updated_utc": self.updated_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BanditArmStateV1:
        alpha = max(1e-6, _as_float(data.get("alpha"), 1.0))
        beta = max(1e-6, _as_float(data.get("beta"), 1.0))
        mean_cost = max(0.0, _as_float(data.get("mean_cost_usd"), 0.0))
        return cls(
            arm_key=str(data.get("arm_key", "")),
            role=str(data.get("role", "")),
            overlay_ids=_as_str_tuple(data.get("overlay_ids")),
            model_tier=str(data.get("model_tier", "")),
            task_family=str(data.get("task_family", "*")) or "*",
            alpha=alpha,
            beta=beta,
            n_observations=max(0, _as_int(data.get("n_observations"), 0)),
            effective_n=max(0.0, _as_float(data.get("effective_n"), 0.0)),
            reward_sum=max(0.0, _as_float(data.get("reward_sum"), 0.0)),
            mean_reward=_clamp(_as_float(data.get("mean_reward"), alpha / (alpha + beta)), 0.0, 1.0),
            mean_cost_usd=mean_cost,
            cost_provenance=_normalize_cost_provenance(data.get("cost_provenance"), mean_cost),
            release_version=str(data.get("release_version", "")),
            updated_utc=str(data.get("updated_utc", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class RankedSpecializationComboV1:
    """Scored and ban-checked (role, overlay_ids, model_tier) recommendation."""

    role: str
    overlay_ids: tuple[str, ...] = ()
    model_tier: str = ""
    resolved_model: str = ""
    task_family: str = ""
    score: float = 0.0
    thompson_sample: float = 0.0
    ucb_score: float = 0.0
    posterior_mean: float = 0.5
    epistemic_uncertainty: float = 1.0
    expected_cost_usd: float = 0.0
    cost_provenance: str = "unmeasured"
    n_observations: int = 0
    effective_n: float = 0.0
    eligible: bool = True
    reject_reason: str = ""
    rationale: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "rationale", _clamp_rationale(self.rationale))

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "overlay_ids": list(self.overlay_ids),
            "model_tier": self.model_tier,
            "resolved_model": self.resolved_model,
            "task_family": self.task_family,
            "score": float(self.score),
            "thompson_sample": float(self.thompson_sample),
            "ucb_score": float(self.ucb_score),
            "posterior_mean": float(self.posterior_mean),
            "epistemic_uncertainty": float(self.epistemic_uncertainty),
            "expected_cost_usd": float(self.expected_cost_usd),
            "cost_provenance": self.cost_provenance,
            "n_observations": int(self.n_observations),
            "effective_n": float(self.effective_n),
            "eligible": bool(self.eligible),
            "reject_reason": self.reject_reason,
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RankedSpecializationComboV1:
        expected_cost = max(0.0, _as_float(data.get("expected_cost_usd"), 0.0))
        return cls(
            role=str(data.get("role", "")),
            overlay_ids=_as_str_tuple(data.get("overlay_ids")),
            model_tier=str(data.get("model_tier", "")),
            resolved_model=str(data.get("resolved_model", "")),
            task_family=normalize_task_family(data.get("task_family", "")),
            score=_as_float(data.get("score"), 0.0),
            thompson_sample=_as_float(data.get("thompson_sample"), 0.0),
            ucb_score=_as_float(data.get("ucb_score"), 0.0),
            posterior_mean=_clamp(_as_float(data.get("posterior_mean"), 0.5), 0.0, 1.0),
            epistemic_uncertainty=_clamp(_as_float(data.get("epistemic_uncertainty"), 1.0), 0.0, 1.0),
            expected_cost_usd=expected_cost,
            cost_provenance=_normalize_cost_provenance(
                data.get("cost_provenance"), expected_cost
            ),
            n_observations=max(0, _as_int(data.get("n_observations"), 0)),
            effective_n=max(0.0, _as_float(data.get("effective_n"), 0.0)),
            eligible=bool(data.get("eligible", True)),
            reject_reason=str(data.get("reject_reason", "")),
            rationale=_clamp_rationale(str(data.get("rationale", ""))),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


# ---------------------------------------------------------------------------
# Cold-Start Priors & Contextual Specialization Bandit
# ---------------------------------------------------------------------------


def default_cold_start_priors() -> tuple[ColdStartPrior, ...]:
    """Return informative Beta cold-start priors for canonical org roles and tiers."""
    return (
        ColdStartPrior(
            role="builder",
            model_tier="worker",
            task_family="*",
            alpha=3.0,
            beta=1.5,
            expected_cost_usd=0.025,
            rationale="Default leaf author prior at worker tier.",
        ),
        ColdStartPrior(
            role="builder",
            model_tier="l3",
            task_family="*",
            alpha=3.5,
            beta=1.5,
            expected_cost_usd=0.045,
            rationale="Moderate-complexity author prior at l3 tier.",
        ),
        ColdStartPrior(
            role="builder",
            model_tier="l2",
            task_family="*",
            alpha=4.0,
            beta=1.5,
            expected_cost_usd=0.08,
            rationale="Higher-assurance feature author prior at l2 tier.",
        ),
        ColdStartPrior(
            role="verifier",
            model_tier="worker",
            task_family="*",
            alpha=3.0,
            beta=1.5,
            expected_cost_usd=0.02,
            rationale="Independent verification prior at worker tier.",
        ),
        ColdStartPrior(
            role="verifier",
            model_tier="l3",
            task_family="*",
            alpha=3.8,
            beta=1.2,
            expected_cost_usd=0.04,
            rationale="Higher-rigor verification prior at l3 tier.",
        ),
        ColdStartPrior(
            role="skeptic",
            model_tier="worker",
            task_family="*",
            alpha=2.8,
            beta=1.4,
            expected_cost_usd=0.02,
            rationale="Adversarial falsification prior at worker tier.",
        ),
        ColdStartPrior(
            role="skeptic",
            model_tier="l3",
            task_family="*",
            alpha=3.5,
            beta=1.3,
            expected_cost_usd=0.04,
            rationale="Deep skeptic audit prior at l3 tier.",
        ),
        ColdStartPrior(
            role="researcher",
            model_tier="worker",
            task_family="*",
            alpha=3.0,
            beta=1.5,
            expected_cost_usd=0.018,
            rationale="Parallel scout/research prior at worker tier.",
        ),
        ColdStartPrior(
            role="chief_of_staff",
            model_tier="worker",
            task_family="*",
            alpha=3.2,
            beta=1.3,
            expected_cost_usd=0.015,
            rationale="Scoped ops delegation prior at worker tier.",
        ),
        ColdStartPrior(
            role="coordinator",
            model_tier="l2",
            task_family="*",
            alpha=3.2,
            beta=1.5,
            expected_cost_usd=0.06,
            rationale="Feature coordinator generalist prior at l2 tier.",
        ),
        ColdStartPrior(
            role="coordinator",
            model_tier="l1",
            task_family="*",
            alpha=3.5,
            beta=1.5,
            expected_cost_usd=0.09,
            rationale="Domain lead coordinator prior at l1 tier.",
        ),
        ColdStartPrior(
            role="coordinator",
            model_tier="l0",
            task_family="*",
            alpha=3.8,
            beta=1.4,
            expected_cost_usd=0.14,
            rationale="Portfolio coordinator prior at l0 tier.",
        ),
        ColdStartPrior(
            role="reviewer",
            model_tier="l3",
            task_family="*",
            alpha=3.3,
            beta=1.4,
            expected_cost_usd=0.04,
            rationale="Code review prior at l3 tier.",
        ),
        ColdStartPrior(
            role="debugger",
            model_tier="l3",
            task_family="*",
            alpha=3.0,
            beta=1.5,
            expected_cost_usd=0.045,
            rationale="Root-cause debugging prior at l3 tier.",
        ),
        ColdStartPrior(
            role="security_auditor",
            model_tier="l2",
            task_family="*",
            alpha=3.4,
            beta=1.3,
            expected_cost_usd=0.075,
            rationale="Security audit prior at l2 tier.",
        ),
    )


def _compute_outcome_composite_reward(
    *,
    verified_pass: bool,
    ci_passed: bool,
    first_pass_merge: bool,
    independent_verifier_passed: bool,
    utilized_behavior_verified: bool,
    rework_cycles: float,
    overhead_steps: float,
    token_cost_usd: float,
) -> float:
    """Compute an honest composite outcome reward in [0.0, 1.0]."""
    quality = (
        (0.45 if verified_pass else 0.0)
        + (0.20 if ci_passed else 0.0)
        + (0.20 if first_pass_merge else 0.0)
        + (0.15 if independent_verifier_passed else 0.0)
    )
    if not utilized_behavior_verified:
        quality *= 0.65
    rework_pen = min(0.25, 0.08 * max(0.0, _as_float(rework_cycles, 0.0)))
    step_pen = min(0.15, 0.01 * max(0.0, _as_float(overhead_steps, 0.0) - 2.0))
    cost_pen = min(0.15, 0.50 * max(0.0, _as_float(token_cost_usd, 0.0)))
    return _clamp(quality - rework_pen - step_pen - cost_pen, 0.0, 1.0)


def _extract_ledger_reward(record: Mapping[str, Any]) -> float | None:
    """Extract an outcome reward in [0, 1] from a routing_ledger record, or None if pre-dispatch."""
    for key in ("reward", "reward_scalar"):
        val = record.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            return _clamp(float(val), 0.0, 1.0)

    status_val = record.get("status")
    status_ok: bool | None = None
    if isinstance(status_val, str):
        status_low = status_val.strip().lower()
        if status_low in (
            "completed",
            "complete",
            "passed",
            "pass",
            "success",
            "done",
            "merged",
            "verified",
        ):
            status_ok = True
        elif status_low in ("failed", "fail", "error", "aborted", "rejected"):
            status_ok = False

    has_outcome = (status_ok is not None) or any(
        k in record
        for k in (
            "pass_first_try",
            "verified_pass",
            "merged",
            "first_pass_ci",
            "ci_passed",
            "first_pass_merge",
            "independent_verifier_passed",
            "success",
            "outcome",
        )
    )
    if not has_outcome:
        return None

    outcome_val = record.get("outcome")
    outcome_ok: bool | None = None
    if isinstance(outcome_val, bool):
        outcome_ok = outcome_val
    elif isinstance(outcome_val, str):
        low = outcome_val.strip().lower()
        if low in ("pass", "passed", "ok", "success", "merged", "verified", "win", "completed", "complete", "done"):
            outcome_ok = True
        elif low in ("fail", "failed", "error", "rejected", "aborted", "rework", "loss"):
            outcome_ok = False

    def _bool_or(key: str, default: bool) -> bool:
        val = record.get(key)
        return val if isinstance(val, bool) else default

    if outcome_ok is not None:
        base_ok = outcome_ok
    elif status_ok is not None:
        base_ok = status_ok
    elif isinstance(record.get("pass_first_try"), bool):
        base_ok = bool(record["pass_first_try"])
    else:
        base_ok = (
            _bool_or("verified_pass", False)
            or _bool_or("merged", False)
            or _bool_or("success", False)
        )
    verified = _bool_or("verified_pass", base_ok)
    ci_ok = _bool_or("ci_passed", _bool_or("first_pass_ci", base_ok))
    first_pass = _bool_or(
        "first_pass_merge",
        _bool_or("pass_first_try", _bool_or("merged", base_ok)),
    )
    indep = _bool_or("independent_verifier_passed", base_ok)
    utilized = _bool_or("utilized_behavior_verified", True)
    rework = _as_float(record.get("rework_cycles", record.get("rework_rounds")), 0.0)
    steps = _as_float(record.get("coordination_overhead_steps", record.get("steps")), 0.0)
    cost = max(
        0.0,
        _as_float(
            record.get("token_cost_usd", record.get("cost_usd", record.get("actual_usd"))),
            0.0,
        ),
    )
    return _compute_outcome_composite_reward(
        verified_pass=verified,
        ci_passed=ci_ok,
        first_pass_merge=first_pass,
        independent_verifier_passed=indep,
        utilized_behavior_verified=utilized,
        rework_cycles=rework,
        overhead_steps=steps,
        token_cost_usd=cost,
    )


def _iter_resilient_jsonl(path: Path) -> tuple[list[dict[str, Any]], int, bool]:
    """Read JSONL resiliently (missing file, UTF-8 BOM, blank lines, malformed lines)."""
    target = Path(path)
    if not target.is_file():
        return ([], 0, True)
    rows: list[dict[str, Any]] = []
    malformed = 0
    try:
        content = target.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return ([], 1, False)
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(parsed, dict):
            malformed += 1
            continue
        rows.append(parsed)
    return (rows, malformed, False)


class ContextualSpecializationBandit:
    """Discounted Beta-Bernoulli contextual bandit for (role, overlay_ids, model_tier) selection."""

    def __init__(
        self,
        *,
        decay_gamma: float = 0.96,
        release_decay: float = 0.85,
        algorithm: str = "thompson",
        ucb_c: float = 1.25,
        seed: int | None = 42,
        cold_start_priors: Sequence[ColdStartPrior] | None = None,
        banned_models: Sequence[str] | None = None,
        config: Mapping[str, Any] | None = None,
        is_child: bool = True,
        release_version: str = "",
        cost_weight: float = 0.15,
    ) -> None:
        gamma = _as_float(decay_gamma, -1.0)
        if not (0.0 < gamma <= 1.0):
            raise ValueError(f"decay_gamma must be in (0.0, 1.0], got {decay_gamma!r}")
        rel_dec = _as_float(release_decay, -1.0)
        if not (0.0 < rel_dec <= 1.0):
            raise ValueError(f"release_decay must be in (0.0, 1.0], got {release_decay!r}")
        algo = str(algorithm or "thompson").strip().lower()
        if algo not in _VALID_BANDIT_ALGORITHMS:
            raise ValueError(
                f"algorithm must be one of {sorted(_VALID_BANDIT_ALGORITHMS)}, got {algorithm!r}"
            )
        ucb_val = _as_float(ucb_c, -1.0)
        if ucb_val < 0.0:
            raise ValueError(f"ucb_c must be >= 0.0, got {ucb_c!r}")
        cw_val = _as_float(cost_weight, -1.0)
        if cw_val < 0.0:
            raise ValueError(f"cost_weight must be >= 0.0, got {cost_weight!r}")

        self.decay_gamma = float(gamma)
        self.release_decay = float(rel_dec)
        self.algorithm = algo
        self.ucb_c = float(ucb_val)
        self.seed = seed
        self._rng = random.Random(seed)
        self.priors: tuple[ColdStartPrior, ...] = (
            tuple(cold_start_priors)
            if cold_start_priors is not None
            else default_cold_start_priors()
        )
        self.banned_models: tuple[str, ...] | None = (
            tuple(str(s).strip().lower() for s in banned_models if str(s).strip())
            if banned_models is not None
            else None
        )
        self.config: dict[str, Any] | None = dict(config) if config is not None else None
        self.is_child = bool(is_child)
        self.release_version = str(release_version or "")
        self.cost_weight = float(cw_val)
        self._arms: dict[str, BanditArmStateV1] = {}

    @staticmethod
    def arm_key(
        role: str,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "",
        task_family: str = "*",
    ) -> str:
        """Build a canonical deterministic key for a contextual specialization arm."""
        norm_role = str(role or "").strip().lower()
        norm_ov = ",".join(
            sorted({str(o).strip().lower() for o in _as_str_tuple(overlay_ids) if str(o).strip()})
        )
        norm_tier = _normalize_tier_key(model_tier) if model_tier else ""
        norm_fam = str(task_family or "*").strip().lower() or "*"
        return f"{norm_role}|[{norm_ov}]|{norm_tier}|{norm_fam}"

    def _matching_prior(
        self,
        role: str,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "",
        task_family: str = "*",
    ) -> ColdStartPrior | None:
        norm_role = str(role or "").strip().lower()
        norm_ovs = {str(o).strip().lower() for o in _as_str_tuple(overlay_ids) if str(o).strip()}
        norm_tier = _normalize_tier_key(model_tier) if model_tier else ""
        norm_fam = str(task_family or "*").strip().lower() or "*"

        best: ColdStartPrior | None = None
        best_spec = -1
        for prior in self.priors:
            if str(prior.role or "").strip().lower() != norm_role:
                continue
            spec = 0
            p_ov = str(prior.overlay_id or "").strip().lower()
            if p_ov:
                if p_ov not in norm_ovs:
                    continue
                spec += 4
            p_tier = _normalize_tier_key(prior.model_tier) if prior.model_tier else ""
            if p_tier:
                if p_tier != norm_tier:
                    continue
                spec += 2
            p_fam = str(prior.task_family or "*").strip().lower() or "*"
            if p_fam != "*":
                if p_fam != norm_fam:
                    continue
                spec += 1
            if spec > best_spec:
                best = prior
                best_spec = spec
        return best

    def _prior_params(
        self,
        role: str,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "",
        task_family: str = "*",
    ) -> tuple[float, float, float]:
        prior = self._matching_prior(role, overlay_ids, model_tier, task_family)
        if prior is None:
            return (1.0, 1.0, 0.0)
        return (
            max(1e-6, _as_float(prior.alpha, 1.0)),
            max(1e-6, _as_float(prior.beta, 1.0)),
            max(0.0, _as_float(prior.expected_cost_usd, 0.0)),
        )

    def get_arm_state(
        self,
        role: str,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "",
        task_family: str = "*",
    ) -> BanditArmStateV1:
        """Return current arm state or a cold-start state seeded from matching prior."""
        key = self.arm_key(role, overlay_ids, model_tier, task_family)
        existing = self._arms.get(key)
        if existing is not None:
            return existing
        p_alpha, p_beta, p_cost = self._prior_params(role, overlay_ids, model_tier, task_family)
        return BanditArmStateV1(
            arm_key=key,
            role=str(role or ""),
            overlay_ids=tuple(sorted({o for o in _as_str_tuple(overlay_ids)})),
            model_tier=_normalize_tier_key(model_tier) if model_tier else "",
            task_family=str(task_family or "*") or "*",
            alpha=round(p_alpha, 6),
            beta=round(p_beta, 6),
            n_observations=0,
            effective_n=0.0,
            reward_sum=0.0,
            mean_reward=round(p_alpha / (p_alpha + p_beta), 6),
            mean_cost_usd=round(p_cost, 6),
            cost_provenance="unmeasured",
            release_version=self.release_version,
            updated_utc="",
        )

    def observe(
        self,
        role: str,
        reward: float,
        *,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "",
        task_family: str = "*",
        cost_usd: float = 0.0,
        cost_provenance: str = "unmeasured",
        release_version: str | None = None,
    ) -> BanditArmStateV1:
        """Update an arm's discounted Beta-Bernoulli posterior from an observed reward."""
        r = _clamp(_as_float(reward, 0.0), 0.0, 1.0)
        cost = max(0.0, _as_float(cost_usd, 0.0))
        norm_prov = _normalize_cost_provenance(cost_provenance, cost)
        key = self.arm_key(role, overlay_ids, model_tier, task_family)
        old = self.get_arm_state(role, overlay_ids, model_tier, task_family)
        p_alpha, p_beta, _p_cost = self._prior_params(role, overlay_ids, model_tier, task_family)

        g = self.decay_gamma
        new_alpha = p_alpha + g * max(0.0, old.alpha - p_alpha) + r
        new_beta = p_beta + g * max(0.0, old.beta - p_beta) + (1.0 - r)
        new_eff_n = g * old.effective_n + 1.0
        new_n = old.n_observations + 1
        new_reward_sum = g * old.reward_sum + r
        new_mean_reward = _clamp(new_reward_sum / max(new_eff_n, 1e-9), 0.0, 1.0)

        if old.n_observations == 0:
            new_mean_cost = cost
            eff_prov = norm_prov
        else:
            new_mean_cost = (g * old.effective_n * old.mean_cost_usd + cost) / max(new_eff_n, 1e-9)
            eff_prov = norm_prov if norm_prov != "unmeasured" else old.cost_provenance

        rel = self.release_version if release_version is None else str(release_version)
        updated = BanditArmStateV1(
            arm_key=key,
            role=old.role,
            overlay_ids=old.overlay_ids,
            model_tier=old.model_tier,
            task_family=old.task_family,
            alpha=round(new_alpha, 6),
            beta=round(new_beta, 6),
            n_observations=new_n,
            effective_n=round(new_eff_n, 6),
            reward_sum=round(new_reward_sum, 6),
            mean_reward=round(new_mean_reward, 6),
            mean_cost_usd=round(new_mean_cost, 6),
            cost_provenance=eff_prov,
            release_version=rel,
            updated_utc=_utc_now_iso(),
        )
        self._arms[key] = updated
        return updated

    def observe_outcome_event(
        self,
        event: RoleOutcomeEventV1 | Mapping[str, Any],
        *,
        model_tier: str = "",
        release_version: str | None = None,
    ) -> BanditArmStateV1:
        """Compute an honest composite reward from a RoleOutcomeEventV1 or dict and observe it."""
        if isinstance(event, RoleOutcomeEventV1):
            role = event.role_id
            overlay_ids = event.overlay_ids
            task_family = event.task_family or "*"
            verified_pass = bool(event.verified_pass)
            ci_passed = bool(event.ci_passed)
            first_pass_merge = bool(event.first_pass_merge)
            independent_verifier_passed = bool(event.independent_verifier_passed)
            utilized_behavior_verified = bool(event.utilized_behavior_verified)
            rework_cycles = event.rework_cycles
            overhead_steps = event.coordination_overhead_steps
            token_cost_usd = max(0.0, float(event.token_cost_usd))
            raw_prov: Any = "hosted_api_receipt" if token_cost_usd > 0.0 else "unmeasured"
            tier = model_tier or "worker"
        elif isinstance(event, Mapping):
            role = str(event.get("role_id") or event.get("role") or "")
            overlay_ids = _as_str_tuple(event.get("overlay_ids"))
            task_family = str(event.get("task_family") or "*") or "*"
            verified_pass = bool(event.get("verified_pass", False))
            ci_passed = bool(event.get("ci_passed", False))
            first_pass_merge = bool(event.get("first_pass_merge", False))
            independent_verifier_passed = bool(event.get("independent_verifier_passed", False))
            utilized_behavior_verified = bool(event.get("utilized_behavior_verified", True))
            rework_cycles = _as_float(event.get("rework_cycles"), 0.0)
            overhead_steps = _as_float(
                event.get("coordination_overhead_steps", event.get("steps")), 0.0
            )
            token_cost_usd = max(
                0.0, _as_float(event.get("token_cost_usd", event.get("cost_usd")), 0.0)
            )
            raw_prov = event.get("cost_provenance")
            tier = model_tier or str(event.get("model_tier") or event.get("tier") or "worker")
        else:
            raise TypeError(
                f"Expected RoleOutcomeEventV1 or Mapping, got {type(event).__name__}"
            )

        reward = _compute_outcome_composite_reward(
            verified_pass=verified_pass,
            ci_passed=ci_passed,
            first_pass_merge=first_pass_merge,
            independent_verifier_passed=independent_verifier_passed,
            utilized_behavior_verified=utilized_behavior_verified,
            rework_cycles=rework_cycles,
            overhead_steps=overhead_steps,
            token_cost_usd=token_cost_usd,
        )
        provenance = _normalize_cost_provenance(raw_prov, token_cost_usd)
        return self.observe(
            role=role,
            reward=reward,
            overlay_ids=overlay_ids,
            model_tier=tier,
            task_family=task_family,
            cost_usd=token_cost_usd,
            cost_provenance=provenance,
            release_version=release_version,
        )

    def advance_release(
        self,
        new_release_version: str,
        *,
        decay_factor: float | None = None,
    ) -> dict[str, Any]:
        """Decay accumulated posterior evidence toward cold-start priors on release rollover."""
        factor = self.release_decay if decay_factor is None else _as_float(decay_factor, -1.0)
        if not (0.0 < factor <= 1.0):
            raise ValueError(f"decay_factor must be in (0.0, 1.0], got {factor!r}")
        previous_release = self.release_version
        self.release_version = str(new_release_version or "")
        now = _utc_now_iso()
        for key, arm in list(self._arms.items()):
            p_alpha, p_beta, _p_cost = self._prior_params(
                arm.role, arm.overlay_ids, arm.model_tier, arm.task_family
            )
            new_alpha = p_alpha + factor * max(0.0, arm.alpha - p_alpha)
            new_beta = p_beta + factor * max(0.0, arm.beta - p_beta)
            new_eff_n = factor * arm.effective_n
            new_reward_sum = factor * arm.reward_sum
            new_mean = (
                _clamp(new_reward_sum / new_eff_n, 0.0, 1.0)
                if new_eff_n > 1e-9
                else _clamp(new_alpha / (new_alpha + new_beta), 0.0, 1.0)
            )
            self._arms[key] = BanditArmStateV1(
                arm_key=arm.arm_key,
                role=arm.role,
                overlay_ids=arm.overlay_ids,
                model_tier=arm.model_tier,
                task_family=arm.task_family,
                alpha=round(new_alpha, 6),
                beta=round(new_beta, 6),
                n_observations=arm.n_observations,
                effective_n=round(new_eff_n, 6),
                reward_sum=round(new_reward_sum, 6),
                mean_reward=round(new_mean, 6),
                mean_cost_usd=arm.mean_cost_usd,
                cost_provenance=arm.cost_provenance,
                release_version=self.release_version,
                updated_utc=now,
            )
        return {
            "previous_release": previous_release,
            "new_release": self.release_version,
            "decay_factor": float(factor),
            "arms_decayed": len(self._arms),
        }

    def ingest_role_outcomes_jsonl(
        self,
        path: str | Path,
        *,
        default_model_tier: str = "worker",
        release_version: str | None = None,
    ) -> dict[str, int]:
        """Resiliently ingest RoleOutcomeEventV1 JSONL lines into bandit arm posteriors."""
        rows, malformed, missing = _iter_resilient_jsonl(Path(path))
        if missing:
            return {"ingested": 0, "skipped": 0, "malformed": 0, "missing_file": 1}
        ingested = 0
        skipped = 0
        for row in rows:
            role = str(row.get("role_id") or row.get("role") or "").strip()
            if not role:
                skipped += 1
                continue
            tier = str(row.get("model_tier") or row.get("tier") or default_model_tier)
            self.observe_outcome_event(row, model_tier=tier, release_version=release_version)
            ingested += 1
        return {
            "ingested": ingested,
            "skipped": skipped,
            "malformed": malformed,
            "missing_file": 0,
        }

    def ingest_routing_ledger_jsonl(
        self,
        path: str | Path,
        *,
        default_role: str = "builder",
        release_version: str | None = None,
    ) -> dict[str, int]:
        """Resiliently ingest routing_ledger.jsonl outcome records into bandit arm posteriors."""
        rows, malformed, missing = _iter_resilient_jsonl(Path(path))
        if missing:
            return {"ingested": 0, "skipped": 0, "malformed": 0, "missing_file": 1}
        ingested = 0
        skipped = 0
        for row in rows:
            reward = _extract_ledger_reward(row)
            if reward is None:
                skipped += 1
                continue
            role = str(
                row.get("role_id") or row.get("role") or row.get("chosen_role") or default_role
            ).strip()
            if not role:
                skipped += 1
                continue
            overlay_ids = _as_str_tuple(row.get("overlay_ids"))
            tier = str(
                row.get("model_tier")
                or row.get("actual_tier")
                or row.get("chosen_tier")
                or row.get("recommended_tier")
                or row.get("tier")
                or "worker"
            )
            family = str(row.get("task_family") or row.get("family") or "*") or "*"
            cost = max(
                0.0,
                _as_float(
                    row.get("token_cost_usd", row.get("cost_usd", row.get("actual_usd"))),
                    0.0,
                ),
            )
            prov = _normalize_cost_provenance(row.get("cost_provenance"), cost)
            self.observe(
                role=role,
                reward=reward,
                overlay_ids=overlay_ids,
                model_tier=tier,
                task_family=family,
                cost_usd=cost,
                cost_provenance=prov,
                release_version=release_version,
            )
            ingested += 1
        return {
            "ingested": ingested,
            "skipped": skipped,
            "malformed": malformed,
            "missing_file": 0,
        }

    def score_combo(
        self,
        role: str,
        overlay_ids: Sequence[str] = (),
        model_tier: str = "worker",
        *,
        task_family: str = "*",
        fit_score: float = 0.5,
        resolved_model: str = "",
        algorithm: str | None = None,
        is_child: bool | None = None,
        banned_models: Sequence[str] | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> RankedSpecializationComboV1:
        """Score one (role, overlay_ids, model_tier) combo using Thompson, UCB, or hybrid."""
        eff_algo = str(algorithm or self.algorithm).strip().lower()
        if eff_algo not in _VALID_BANDIT_ALGORITHMS:
            raise ValueError(
                f"algorithm must be one of {sorted(_VALID_BANDIT_ALGORITHMS)}, got {algorithm!r}"
            )
        eff_config = config if config is not None else self.config
        eff_is_child = self.is_child if is_child is None else bool(is_child)
        eff_banned = self.banned_models if banned_models is None else banned_models

        policy = _resolve_effective_banned_policy(eff_config, is_child=eff_is_child)
        norm_tier = _normalize_tier_key(model_tier) if model_tier else "worker"
        tier_models: dict[str, str] = policy["tier_models"]
        explicit_model = str(resolved_model or "").strip()
        configured_tier_model = tier_models.get(norm_tier, "")
        eff_model = explicit_model or configured_tier_model

        eligible = True
        reject_reason = ""
        banned_tier, reason_tier = is_model_or_tier_banned(
            norm_tier,
            eff_banned,
            is_child=eff_is_child,
            config=eff_config,
        )
        if banned_tier:
            eligible = False
            reject_reason = reason_tier
        elif explicit_model and explicit_model != configured_tier_model:
            tier_allow = policy.get("allow_overrides_map", {}).get(norm_tier, ())
            banned_mod, reason_mod = is_model_or_tier_banned(
                explicit_model,
                eff_banned,
                allow_overrides=tier_allow,
                is_child=eff_is_child,
                config=eff_config,
            )
            if banned_mod:
                eligible = False
                reject_reason = reason_mod

        arm = self.get_arm_state(role, overlay_ids, norm_tier, task_family)
        alpha = max(1e-6, arm.alpha)
        beta = max(1e-6, arm.beta)
        total_ab = alpha + beta
        posterior_mean = _clamp(alpha / total_ab, 0.0, 1.0)
        variance = (alpha * beta) / ((total_ab * total_ab) * (total_ab + 1.0))
        uncertainty = _clamp(math.sqrt(max(0.0, variance)) * 2.0, 0.0, 1.0)

        g_a = self._rng.gammavariate(alpha, 1.0)
        g_b = self._rng.gammavariate(beta, 1.0)
        thompson_sample = (
            _clamp(g_a / (g_a + g_b), 0.0, 1.0) if (g_a + g_b) > 0.0 else posterior_mean
        )

        total_eff = max(1.0, sum(a.effective_n for a in self._arms.values()))
        bonus = self.ucb_c * math.sqrt(math.log(total_eff + 2.0) / (max(0.0, arm.effective_n) + 1.0))
        ucb_score = _clamp(posterior_mean + 0.25 * bonus, 0.0, 1.5)

        if eff_algo == "thompson":
            bandit_term = thompson_sample
        elif eff_algo == "ucb":
            bandit_term = min(1.0, ucb_score)
        else:
            bandit_term = 0.5 * thompson_sample + 0.5 * min(1.0, ucb_score)

        fit = _clamp(_as_float(fit_score, 0.5), 0.0, 1.0)
        cost_penalty = self.cost_weight * min(1.0, max(0.0, arm.mean_cost_usd) / 0.10)
        if eligible:
            score = _clamp(0.40 * fit + 0.60 * bandit_term - cost_penalty, 0.0, 1.0)
            rationale = (
                f"{eff_algo} score={score:.4f} (fit={fit:.3f}, mean={posterior_mean:.3f}, "
                f"ts={thompson_sample:.3f}, ucb={ucb_score:.3f}, n={arm.n_observations}, "
                f"tier={norm_tier}, cost_prov={arm.cost_provenance})"
            )
        else:
            score = 0.0
            rationale = f"Ineligible ({norm_tier}/{eff_model}): {reject_reason}"

        return RankedSpecializationComboV1(
            role=str(role or ""),
            overlay_ids=arm.overlay_ids,
            model_tier=norm_tier,
            resolved_model=eff_model,
            task_family=str(task_family or "*") or "*",
            score=round(score, 6),
            thompson_sample=round(thompson_sample, 6),
            ucb_score=round(ucb_score, 6),
            posterior_mean=round(posterior_mean, 6),
            epistemic_uncertainty=round(uncertainty, 6),
            expected_cost_usd=round(arm.mean_cost_usd, 6),
            cost_provenance=arm.cost_provenance,
            n_observations=arm.n_observations,
            effective_n=round(arm.effective_n, 6),
            eligible=eligible,
            reject_reason=reject_reason,
            rationale=_clamp_rationale(rationale),
        )

    def rank_combinations(
        self,
        combinations: Sequence[Mapping[str, Any]],
        *,
        task_family: str = "*",
        task_text: str = "",
        task_tags: Sequence[str] = (),
        algorithm: str | None = None,
        is_child: bool | None = None,
        banned_models: Sequence[str] | None = None,
        config: Mapping[str, Any] | None = None,
        include_ineligible: bool = True,
    ) -> list[RankedSpecializationComboV1]:
        """Rank a sequence of (role, overlay_ids, model_tier) candidate mappings."""
        combined_task_lower = " ".join([task_text, task_family, " ".join(task_tags)]).lower()
        task_tags_norm = {str(t).strip().lower() for t in task_tags if str(t).strip()}

        ranked: list[RankedSpecializationComboV1] = []
        for combo in combinations:
            role = str(combo.get("role", ""))
            overlay_ids = _as_str_tuple(combo.get("overlay_ids"))
            model_tier = str(combo.get("model_tier") or "worker")
            resolved_model = str(combo.get("resolved_model") or combo.get("model") or "")
            if "fit_score" in combo and combo["fit_score"] is not None:
                fit = _clamp(_as_float(combo["fit_score"], 0.5), 0.0, 1.0)
            elif task_text or task_tags:
                fit = _local_fit_score(
                    task_text=task_text,
                    task_family=task_family,
                    task_tags=task_tags,
                    candidate=combo,
                )
            else:
                fit = 0.5

            scored = self.score_combo(
                role=role,
                overlay_ids=overlay_ids,
                model_tier=model_tier,
                task_family=str(combo.get("task_family") or task_family or "*"),
                fit_score=fit,
                resolved_model=resolved_model,
                algorithm=algorithm,
                is_child=is_child,
                banned_models=banned_models,
                config=config,
            )

            status = str(combo.get("status", "active") or "active").strip().lower()
            extra_reject = ""
            if scored.eligible and status in _STALE_STATUSES:
                extra_reject = f"stale_overlay_status:{status}"
            if scored.eligible and not extra_reject:
                for bound in _as_str_tuple(combo.get("non_applicability_bounds")):
                    b_norm = bound.strip().lower()
                    if b_norm and (b_norm in combined_task_lower or b_norm in task_tags_norm):
                        extra_reject = f"non_applicability_violation:{bound}"
                        break

            if extra_reject:
                scored = RankedSpecializationComboV1(
                    role=scored.role,
                    overlay_ids=scored.overlay_ids,
                    model_tier=scored.model_tier,
                    resolved_model=scored.resolved_model,
                    task_family=scored.task_family,
                    score=0.0,
                    thompson_sample=scored.thompson_sample,
                    ucb_score=scored.ucb_score,
                    posterior_mean=scored.posterior_mean,
                    epistemic_uncertainty=scored.epistemic_uncertainty,
                    expected_cost_usd=scored.expected_cost_usd,
                    cost_provenance=scored.cost_provenance,
                    n_observations=scored.n_observations,
                    effective_n=scored.effective_n,
                    eligible=False,
                    reject_reason=extra_reject,
                    rationale=_clamp_rationale(f"Ineligible ({scored.model_tier}): {extra_reject}"),
                )

            if include_ineligible or scored.eligible:
                ranked.append(scored)

        ranked.sort(
            key=lambda c: (
                not c.eligible,
                -c.score,
                -c.posterior_mean,
                c.epistemic_uncertainty,
                c.expected_cost_usd,
                c.role,
                c.model_tier,
            )
        )
        return ranked

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "decay_gamma": self.decay_gamma,
            "release_decay": self.release_decay,
            "algorithm": self.algorithm,
            "ucb_c": self.ucb_c,
            "seed": self.seed,
            "is_child": self.is_child,
            "release_version": self.release_version,
            "cost_weight": self.cost_weight,
            "banned_models": list(self.banned_models) if self.banned_models is not None else None,
            "priors": [p.to_dict() for p in self.priors],
            "arms": {k: self._arms[k].to_dict() for k in sorted(self._arms.keys())},
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContextualSpecializationBandit:
        raw_priors = data.get("priors")
        priors = (
            tuple(
                p if isinstance(p, ColdStartPrior) else ColdStartPrior.from_dict(p)
                for p in raw_priors
                if isinstance(p, (ColdStartPrior, Mapping))
            )
            if isinstance(raw_priors, (list, tuple))
            else None
        )
        raw_banned = data.get("banned_models")
        banned = (
            tuple(str(s) for s in raw_banned if str(s).strip())
            if isinstance(raw_banned, (list, tuple))
            else None
        )
        raw_seed = data.get("seed", 42)
        seed = int(raw_seed) if isinstance(raw_seed, int) and not isinstance(raw_seed, bool) else None
        bandit = cls(
            decay_gamma=_as_float(data.get("decay_gamma"), 0.96),
            release_decay=_as_float(data.get("release_decay"), 0.85),
            algorithm=str(data.get("algorithm", "thompson")),
            ucb_c=_as_float(data.get("ucb_c"), 1.25),
            seed=seed,
            cold_start_priors=priors,
            banned_models=banned,
            is_child=bool(data.get("is_child", True)),
            release_version=str(data.get("release_version", "")),
            cost_weight=_as_float(data.get("cost_weight"), 0.15),
        )
        raw_arms = data.get("arms")
        if isinstance(raw_arms, Mapping):
            for key, state in raw_arms.items():
                if isinstance(state, Mapping):
                    arm = BanditArmStateV1.from_dict(state)
                    bandit._arms[str(key)] = arm
        return bandit

    def save(self, path: str | Path) -> Path:
        """Atomically persist bandit state to JSON."""
        target = Path(path)
        payload = json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        lock = _get_path_lock(target)
        with lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, target)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        return target

    @classmethod
    def load(cls, path: str | Path) -> ContextualSpecializationBandit:
        """Load persisted bandit state from JSON."""
        target = Path(path)
        lock = _get_path_lock(target)
        with lock:
            raw = json.loads(target.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, Mapping):
            raise ValueError(
                f"Expected JSON object in bandit state file {target}, got {type(raw).__name__}"
            )
        return cls.from_dict(raw)


def rank_role_overlay_tier_combos(
    task_text: str,
    task_family: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    model_tiers: Sequence[str] = ("worker", "l3", "l2"),
    bandit: ContextualSpecializationBandit | None = None,
    scorecards: Mapping[tuple[str, str, str], RoleScorecardV1] | None = None,
    task_tags: Sequence[str] = (),
    banned_models: Sequence[str] | None = None,
    config: Mapping[str, Any] | None = None,
    is_child: bool = True,
    algorithm: str | None = None,
) -> list[RankedSpecializationComboV1]:
    """Rank (role, overlay_ids, model_tier) combinations for a task fail-closed."""
    active_bandit = bandit
    if active_bandit is None:
        active_bandit = ContextualSpecializationBandit(
            algorithm=algorithm or "thompson",
            banned_models=banned_models,
            config=config,
            is_child=is_child,
        )
        if scorecards:
            for sc in scorecards.values():
                if sc.n_attempts <= 0:
                    continue
                rate = _clamp(sc.n_verified / sc.n_attempts, 0.0, 1.0)
                active_bandit.observe(
                    role=sc.role_id,
                    reward=rate,
                    model_tier="worker",
                    task_family=sc.task_family or task_family or "*",
                    cost_usd=max(0.0, sc.mean_token_cost),
                    cost_provenance="hosted_api_receipt" if sc.mean_token_cost > 0.0 else "unmeasured",
                )

    tiers = tuple(str(t).strip() for t in model_tiers if str(t).strip()) or ("worker",)
    expanded: list[dict[str, Any]] = []
    for cand in candidates:
        fit = _local_fit_score(
            task_text=task_text,
            task_family=task_family,
            task_tags=task_tags,
            candidate=cand,
        )
        explicit_tier = str(cand.get("model_tier") or "").strip()
        cand_tiers = (explicit_tier,) if (explicit_tier and not model_tiers) else tiers
        for tier in cand_tiers:
            entry = dict(cand)
            entry["model_tier"] = tier
            entry["fit_score"] = fit
            entry.setdefault("task_family", task_family or "*")
            expanded.append(entry)

    return active_bandit.rank_combinations(
        expanded,
        task_family=task_family or "*",
        task_text=task_text,
        task_tags=task_tags,
        algorithm=algorithm,
        is_child=is_child,
        banned_models=banned_models,
        config=config,
        include_ineligible=True,
    )


# ---------------------------------------------------------------------------
# Calibration & DyLAN Importance Math
# ---------------------------------------------------------------------------


def wilson_ci_95(successes: int, total: int) -> tuple[float, float]:
    """Compute the exact 95% Wilson score confidence interval clamped to [0, 1]."""
    if isinstance(successes, bool) or isinstance(total, bool):
        raise TypeError("successes and total must be integers, not bool")
    if total <= 0:
        return (0.0, 1.0)
    if successes < 0 or successes > total:
        raise ValueError(f"successes ({successes}) must satisfy 0 <= successes <= total ({total})")

    p_hat = successes / total
    z = _WILSON_Z_95
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p_hat + z2 / (2.0 * total)) / denom
    radicand = (p_hat * (1.0 - p_hat) + z2 / (4.0 * total)) / total
    half = (z * math.sqrt(max(0.0, radicand))) / denom
    low = _clamp(center - half, 0.0, 1.0)
    high = _clamp(center + half, 0.0, 1.0)
    return (low, high)


def compute_brier_score(pairs: Sequence[tuple[float, bool]]) -> float:
    """Compute Brier score over (predicted_probability, bool_outcome) pairs."""
    validated = _validate_prob_bool_pairs(pairs)
    if not validated:
        return 0.0
    total = sum((p - (1.0 if y else 0.0)) ** 2 for p, y in validated)
    return _clamp(total / len(validated), 0.0, 1.0)


def compute_ece_10bin(pairs: Sequence[tuple[float, bool]]) -> float:
    """Compute 10-bin Expected Calibration Error over (prob, bool_outcome) pairs."""
    validated = _validate_prob_bool_pairs(pairs)
    if not validated:
        return 0.0

    n = len(validated)
    bin_confs: list[list[float]] = [[] for _ in range(10)]
    bin_accs: list[list[float]] = [[] for _ in range(10)]
    for p, y in validated:
        idx = min(int(p * 10.0), 9)
        bin_confs[idx].append(p)
        bin_accs[idx].append(1.0 if y else 0.0)

    ece = 0.0
    for confs, accs in zip(bin_confs, bin_accs):
        if not confs:
            continue
        avg_conf = sum(confs) / len(confs)
        avg_acc = sum(accs) / len(accs)
        ece += (len(confs) / n) * abs(avg_conf - avg_acc)
    return _clamp(ece, 0.0, 1.0)


def compute_dylan_importance(
    role_scorecard: RoleScorecardV1,
    baseline_pass_rate: float,
    baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
) -> float:
    """Compute cost-adjusted marginal verified-pass lift relative to baseline.

    Safely guards against zero-cost division and returns a finite float in [-10, 10].
    """
    base_rate = _as_float(baseline_pass_rate, 0.5)
    if role_scorecard.n_attempts > 0:
        pass_rate = role_scorecard.n_verified / role_scorecard.n_attempts
    else:
        pass_rate = base_rate
    delta = pass_rate - base_rate
    cost = max(_as_float(role_scorecard.mean_token_cost, 0.0), 1e-6)
    base_cost = max(_as_float(baseline_cost_usd, DEFAULT_BASELINE_COST_USD), 1e-6)
    cost_ratio = min(max(base_cost / cost, 0.1), 10.0)
    raw = delta * cost_ratio
    if not math.isfinite(raw):
        return 0.0
    return _clamp(raw, -10.0, 10.0)


# ---------------------------------------------------------------------------
# Candidate Scoring & Selection Engine
# ---------------------------------------------------------------------------


def _local_fit_score(
    *,
    task_text: str,
    task_family: str,
    task_tags: Sequence[str],
    candidate: Mapping[str, Any],
) -> float:
    """Deterministic lexical and task-family fit score in [0.0, 1.0]."""
    task_family_norm = task_family.strip().lower()
    combined_task_text = " ".join([task_text, task_family, " ".join(task_tags)]).lower()
    task_tokens = _tokenize(combined_task_text)
    task_tag_set = {t.strip().lower() for t in task_tags if str(t).strip()}

    cand_families = [
        str(f).strip().lower() for f in (candidate.get("task_families") or ()) if str(f).strip()
    ]
    family_match = 0.0
    if cand_families and task_family_norm:
        if task_family_norm in cand_families:
            family_match = 1.0
        elif any(
            (task_family_norm in cf or cf in task_family_norm) for cf in cand_families
        ):
            family_match = 0.5

    raw_tags: list[str] = []
    for key in ("tags", "keywords"):
        val = candidate.get(key)
        if isinstance(val, str):
            raw_tags.append(val)
        elif isinstance(val, (list, tuple, set, frozenset)):
            raw_tags.extend(str(item) for item in val)
    cand_role = str(candidate.get("role", "")).strip().lower()
    if cand_role:
        raw_tags.append(cand_role)

    tag_items = [t.strip().lower() for t in raw_tags if t.strip()]
    tag_hits = 0.0
    for tag in tag_items:
        if tag in task_tag_set:
            tag_hits += 1.0
        elif len(tag) >= 2 and tag in combined_task_text:
            tag_hits += 1.0
        else:
            tag_toks = _tokenize(tag)
            if tag_toks and tag_toks.issubset(task_tokens):
                tag_hits += 1.0

    # Also reward overlay_id token overlap lightly if no explicit tags matched.
    overlay_toks = _tokenize(" ".join(_as_str_tuple(candidate.get("overlay_ids"))))
    if not tag_items and overlay_toks:
        tag_items = list(overlay_toks)
        tag_hits = float(len(overlay_toks & task_tokens))

    if tag_items:
        denom = max(min(len(tag_items), 3), 1)
        tag_score = min(1.0, tag_hits / denom)
    else:
        tag_score = 0.0

    if cand_families:
        fit = 0.45 * family_match + 0.55 * tag_score
    else:
        fit = tag_score
    return _clamp(fit, 0.0, 1.0)


def _lookup_scorecard(
    scorecards: Mapping[tuple[str, str, str], RoleScorecardV1] | None,
    role: str,
    prompt_sha256: str,
    task_family: str,
) -> RoleScorecardV1 | None:
    if not scorecards:
        return None
    exact = scorecards.get((role, prompt_sha256, task_family))
    if exact is not None:
        return exact
    empty_sha = scorecards.get((role, "", task_family))
    if empty_sha is not None:
        return empty_sha
    best: RoleScorecardV1 | None = None
    for (r, _sha, fam), sc in scorecards.items():
        if r == role and fam == task_family:
            if best is None or sc.n_attempts > best.n_attempts:
                best = sc
    return best


def _resolve_jev_scorer(
    jev_scorer: Callable[[str, Mapping[str, Any]], float] | None,
    use_jev: bool,
) -> tuple[Callable[[str, Mapping[str, Any]], float] | None, str, str]:
    if jev_scorer is not None:
        return jev_scorer, "jev_local", ""
    if use_jev:
        jev_gates: Any | None = None
        try:
            import scripts.jev_gates as jev_gates  # type: ignore[import-not-found]
        except Exception as exc:
            jev_path = (
                Path(__file__).resolve().parent.parent / "scripts" / "jev_gates.py"
            )
            if not jev_path.exists():
                return (
                    None,
                    "local_fallback",
                    f"jev_import_error:{type(exc).__name__}:{exc}",
                )
            try:
                import importlib.util

                spec = importlib.util.spec_from_file_location(
                    "scripts.jev_gates", jev_path
                )
                if spec is None or spec.loader is None:
                    return (
                        None,
                        "local_fallback",
                        f"jev_import_error:{type(exc).__name__}:{exc}",
                    )
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                jev_gates = mod
            except Exception as fallback_exc:
                return (
                    None,
                    "local_fallback",
                    f"jev_import_error:{type(fallback_exc).__name__}:{fallback_exc}",
                )
        for attr in ("score_candidate_fit", "score_fit"):
            fn = getattr(jev_gates, attr, None)
            if callable(fn):
                return fn, "jev_local", ""
        return None, "local_fallback", "jev_gates_missing_fit_scorer"
    return None, "local_fallback", "jev_disabled_offline_default"


def select_specialist(
    task_text: str,
    task_family: str,
    candidates: Sequence[Mapping[str, Any]],
    *,
    scorecards: Mapping[tuple[str, str, str], RoleScorecardV1] | None = None,
    task_features: Mapping[str, Any] | None = None,
    task_tags: Sequence[str] = (),
    task_signature: str = "",
    conversation_id: str = "",
    outcome_link_id: str = "",
    level: str = "L3",
    selection_arm: str = "specialist",
    abstain_threshold: float = DEFAULT_ABSTAIN_THRESHOLD,
    generalist_role: str = "coordinator",
    generalist_overlay_ids: tuple[str, ...] = (),
    generalist_native_agent_type: str = "self",
    jev_scorer: Callable[[str, Mapping[str, Any]], float] | None = None,
    use_jev: bool = False,
    baseline_pass_rate: float = 0.5,
    baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
    prompt_version: str = "1.0",
    delivered_prompt_text: str = "",
    delivered_prompt_sha256: str = "",
    bandit: ContextualSpecializationBandit | None = None,
    model_tier_candidates: Sequence[str] | None = None,
    banned_models: Sequence[str] | None = None,
    config: Mapping[str, Any] | None = None,
    is_child: bool = True,
) -> SelectionReceiptV1:
    """Select a specialist role from candidates with zero-leakage and OOS abstention."""
    if task_features is not None:
        validate_dispatch_features(
            task_features,
            context="select_specialist.task_features",
            allow_extra=True,
        )

    active_jev, scorer_backend, fallback_reason = _resolve_jev_scorer(jev_scorer, use_jev)

    # Compute fit scores (if jev_scorer fails for any candidate, explicitly fall back for all).
    fit_scores: list[float] = []
    if active_jev is not None:
        try:
            for cand in candidates:
                raw_score = active_jev(task_text, cand)
                if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                    raise TypeError(
                        f"jev_scorer must return a finite int/float, got {type(raw_score).__name__}"
                    )
                numeric_score = float(raw_score)
                if not math.isfinite(numeric_score):
                    raise ValueError(
                        f"jev_scorer returned non-finite score: {raw_score!r}"
                    )
                fit_scores.append(_clamp(numeric_score, 0.0, 1.0))
        except Exception as exc:
            scorer_backend = "local_fallback"
            fallback_reason = f"jev_scorer_error:{type(exc).__name__}:{exc}"
            fit_scores = [
                _local_fit_score(
                    task_text=task_text,
                    task_family=task_family,
                    task_tags=task_tags,
                    candidate=cand,
                )
                for cand in candidates
            ]
    else:
        fit_scores = [
            _local_fit_score(
                task_text=task_text,
                task_family=task_family,
                task_tags=task_tags,
                candidate=cand,
            )
            for cand in candidates
        ]

    combined_task_lower = " ".join([task_text, task_family, " ".join(task_tags)]).lower()
    task_tags_norm = {str(t).strip().lower() for t in task_tags if str(t).strip()}

    evaluated: list[SelectionCandidateV1] = []
    native_agent_types: dict[tuple[str, tuple[str, ...]], str] = {}
    any_boundary_violation = False

    for cand, fit_score in zip(candidates, fit_scores):
        role = str(cand.get("role", ""))
        overlay_ids = _as_str_tuple(cand.get("overlay_ids"))
        prompt_sha = str(cand.get("prompt_sha256", ""))
        native_agent_types[(role, overlay_ids)] = str(cand.get("native_agent_type", "self") or "self")

        eligible = True
        reject_reason = ""

        # 1. Stale / superseded check
        status = str(cand.get("status", "active") or "active").strip().lower()
        if status in _STALE_STATUSES:
            eligible = False
            reject_reason = f"stale_overlay_status:{status}"

        # 2. Non-applicability bounds check
        if eligible:
            bounds = _as_str_tuple(cand.get("non_applicability_bounds"))
            for bound in bounds:
                bound_norm = bound.strip().lower()
                if not bound_norm:
                    continue
                if bound_norm in combined_task_lower or bound_norm in task_tags_norm:
                    eligible = False
                    reject_reason = f"non_applicability_violation:{bound}"
                    any_boundary_violation = True
                    break

        # 3. Optional banned-model check when new policy kwargs or candidate model fields are used
        enforce_policy = (
            bandit is not None
            or model_tier_candidates is not None
            or banned_models is not None
            or config is not None
        )
        best_tier_combo: RankedSpecializationComboV1 | None = None
        if eligible and enforce_policy:
            cand_model = str(cand.get("resolved_model") or cand.get("model") or "").strip()
            cand_tier = str(cand.get("model_tier") or "").strip()
            if cand_model:
                is_bad, bad_reason = is_model_or_tier_banned(
                    cand_model,
                    banned_models,
                    is_child=is_child,
                    config=config,
                )
                if is_bad:
                    eligible = False
                    reject_reason = bad_reason
            elif cand_tier:
                is_bad, bad_reason = is_model_or_tier_banned(
                    cand_tier,
                    banned_models,
                    is_child=is_child,
                    config=config,
                )
                if is_bad:
                    eligible = False
                    reject_reason = bad_reason

            if eligible and model_tier_candidates is not None:
                tiers_to_try = [str(t).strip() for t in model_tier_candidates if str(t).strip()]
                allowed_tiers = []
                last_tier_reason = ""
                for tier_name in tiers_to_try:
                    t_bad, t_reason = is_model_or_tier_banned(
                        tier_name,
                        banned_models,
                        is_child=is_child,
                        config=config,
                    )
                    if t_bad:
                        last_tier_reason = t_reason
                    else:
                        allowed_tiers.append(tier_name)
                if not tiers_to_try or not allowed_tiers:
                    eligible = False
                    reject_reason = last_tier_reason or "all_model_tiers_banned"
                elif bandit is not None:
                    scored_tiers = [
                        bandit.score_combo(
                            role=role,
                            overlay_ids=overlay_ids,
                            model_tier=tier_name,
                            task_family=task_family or "*",
                            fit_score=fit_score,
                            is_child=is_child,
                            banned_models=banned_models,
                            config=config,
                        )
                        for tier_name in allowed_tiers
                    ]
                    eligible_tiers = [st for st in scored_tiers if st.eligible]
                    if eligible_tiers:
                        eligible_tiers.sort(
                            key=lambda st: (
                                -st.score,
                                -st.posterior_mean,
                                st.epistemic_uncertainty,
                                st.expected_cost_usd,
                                st.model_tier,
                            )
                        )
                        best_tier_combo = eligible_tiers[0]
                    else:
                        eligible = False
                        reject_reason = scored_tiers[0].reject_reason or "all_model_tiers_banned"
            elif eligible and bandit is not None:
                best_tier_combo = bandit.score_combo(
                    role=role,
                    overlay_ids=overlay_ids,
                    model_tier=cand_tier or "worker",
                    task_family=task_family or "*",
                    fit_score=fit_score,
                    resolved_model=cand_model,
                    is_child=is_child,
                    banned_models=banned_models,
                    config=config,
                )
                if not best_tier_combo.eligible:
                    eligible = False
                    reject_reason = best_tier_combo.reject_reason

        # 4. Prior outcome, DyLAN importance, uncertainty, combined score
        sc = _lookup_scorecard(scorecards, role, prompt_sha, task_family)
        if sc is not None:
            prior_outcome = (sc.n_verified + 1.0) / (sc.n_attempts + 2.0)
            dylan_imp = compute_dylan_importance(sc, baseline_pass_rate, baseline_cost_usd)
            uncertainty = _clamp(sc.epistemic_uncertainty, 0.0, 1.0)
        else:
            prior_outcome = _clamp(_as_float(cand.get("base_prior"), 0.5), 0.0, 1.0)
            dylan_imp = 0.0
            uncertainty = 1.0

        if best_tier_combo is not None and eligible:
            prior_outcome = _clamp(0.50 * prior_outcome + 0.50 * best_tier_combo.posterior_mean, 0.0, 1.0)
            uncertainty = min(uncertainty, best_tier_combo.epistemic_uncertainty)
            legacy_combined = _clamp(
                0.50 * fit_score + 0.35 * prior_outcome + 0.15 * _scale_dylan_to_unit(dylan_imp),
                0.0,
                1.0,
            )
            combined = _clamp(0.50 * legacy_combined + 0.50 * best_tier_combo.score, 0.0, 1.0)
        else:
            combined = _clamp(
                0.50 * fit_score + 0.35 * prior_outcome + 0.15 * _scale_dylan_to_unit(dylan_imp),
                0.0,
                1.0,
            )

        evaluated.append(
            SelectionCandidateV1(
                role=role,
                overlay_ids=overlay_ids,
                fit_score=round(fit_score, 6),
                prior_outcome_score=round(prior_outcome, 6),
                dylan_importance=round(dylan_imp, 6),
                uncertainty=round(uncertainty, 6),
                combined_score=round(combined, 6),
                eligible=eligible,
                reject_reason=reject_reason,
            )
        )

    eligible_candidates = [c for c in evaluated if c.eligible]
    eligible_candidates.sort(
        key=lambda c: (
            -c.combined_score,
            -c.fit_score,
            -c.prior_outcome_score,
            c.uncertainty,
            c.role,
        )
    )

    boundary_check_passed = True
    if not eligible_candidates:
        chosen_role = generalist_role
        chosen_overlay_ids = tuple(generalist_overlay_ids)
        chosen_native = generalist_native_agent_type
        abstained = True
        confidence = 0.0
        reasons = [c.reject_reason for c in evaluated if c.reject_reason]
        abstention_reason = (
            f"all_candidates_ineligible:{';'.join(reasons[:3])}"
            if reasons
            else "all_candidates_ineligible:no_candidates"
        )
        if any_boundary_violation:
            boundary_check_passed = False
        rationale = f"Abstained to {generalist_role}: {abstention_reason}"
    else:
        top = eligible_candidates[0]
        confidence = round(top.combined_score, 4)
        if top.combined_score < abstain_threshold:
            chosen_role = generalist_role
            chosen_overlay_ids = tuple(generalist_overlay_ids)
            chosen_native = generalist_native_agent_type
            abstained = True
            abstention_reason = (
                f"below_abstain_threshold:{top.combined_score:.4f}<{abstain_threshold:.4f}"
            )
            rationale = (
                f"Abstained to {generalist_role}: best eligible {top.role} "
                f"scored {top.combined_score:.4f} < {abstain_threshold:.4f} "
                f"(backend={scorer_backend})."
            )
        else:
            chosen_role = top.role
            chosen_overlay_ids = top.overlay_ids
            chosen_native = native_agent_types.get((top.role, top.overlay_ids), "self")
            abstained = False
            abstention_reason = ""
            rationale = (
                f"Selected {top.role} (score={top.combined_score:.4f}, "
                f"fit={top.fit_score:.3f}, prior={top.prior_outcome_score:.3f}, "
                f"dylan={top.dylan_importance:.3f}, backend={scorer_backend})."
            )

    final_prompt_sha = delivered_prompt_sha256 or (
        _sha256_text(delivered_prompt_text) if delivered_prompt_text else ""
    )
    final_receipt_id = f"sel-{uuid.uuid4().hex[:16]}"
    final_link_id = outcome_link_id or f"lnk-{uuid.uuid4().hex[:16]}"

    return SelectionReceiptV1(
        schema_version="1.0",
        receipt_id=final_receipt_id,
        outcome_link_id=final_link_id,
        conversation_id=conversation_id,
        task_signature=task_signature,
        task_family=task_family,
        selection_arm=selection_arm,
        level=level,
        candidates=tuple(evaluated),
        chosen_role=chosen_role,
        chosen_overlay_ids=chosen_overlay_ids,
        native_agent_type=chosen_native,
        confidence=confidence,
        abstain_threshold=float(abstain_threshold),
        abstained_to_generalist=abstained,
        abstention_reason=abstention_reason,
        rationale=_clamp_rationale(rationale),
        scorer_backend=scorer_backend,
        fallback_reason=fallback_reason,
        prompt_version=prompt_version,
        delivered_prompt_sha256=final_prompt_sha,
        boundary_check_passed=boundary_check_passed,
        created_utc=_utc_now_iso(),
    )


# ---------------------------------------------------------------------------
# Persistence Store
# ---------------------------------------------------------------------------


def _recompute_scorecard(
    key: tuple[str, str, str],
    events: Sequence[RoleOutcomeEventV1],
    *,
    baseline_pass_rate: float = 0.5,
    baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
) -> RoleScorecardV1:
    role_id, prompt_sha256, task_family = key
    n_attempts = len(events)
    if n_attempts == 0:
        return RoleScorecardV1(
            role_id=role_id,
            prompt_sha256=prompt_sha256,
            task_family=task_family,
            updated_utc=_utc_now_iso(),
        )

    n_verified = sum(1 for e in events if e.verified_pass)
    first_pass_merge_rate = sum(1 for e in events if e.first_pass_merge) / n_attempts
    ci_pass_rate = sum(1 for e in events if e.ci_passed) / n_attempts
    independent_verifier_pass_rate = (
        sum(1 for e in events if e.independent_verifier_passed) / n_attempts
    )
    mean_rework_cycles = sum(e.rework_cycles for e in events) / n_attempts
    mean_coordination_overhead_steps = (
        sum(e.coordination_overhead_steps for e in events) / n_attempts
    )
    mean_token_cost = sum(e.token_cost_usd for e in events) / n_attempts
    mean_latency_sec = sum(e.latency_sec for e in events) / n_attempts

    ci_low, ci_high = wilson_ci_95(n_verified, n_attempts)
    pairs = [
        (_clamp(e.predicted_confidence, 0.0, 1.0), bool(e.verified_pass)) for e in events
    ]
    brier = compute_brier_score(pairs)
    ece = compute_ece_10bin(pairs)
    epistemic_uncertainty = _clamp(ci_high - ci_low, 0.0, 1.0)
    utilized_verified = all(e.utilized_behavior_verified for e in events)
    saturation_flagged = n_attempts >= 10 and ci_low >= 0.90

    temp_card = RoleScorecardV1(
        role_id=role_id,
        prompt_sha256=prompt_sha256,
        task_family=task_family,
        n_attempts=n_attempts,
        n_verified=n_verified,
        mean_token_cost=mean_token_cost,
    )
    dylan_imp = compute_dylan_importance(temp_card, baseline_pass_rate, baseline_cost_usd)

    return RoleScorecardV1(
        schema_version="1.0",
        role_id=role_id,
        prompt_sha256=prompt_sha256,
        task_family=task_family,
        n_attempts=n_attempts,
        n_verified=n_verified,
        first_pass_merge_rate=round(first_pass_merge_rate, 6),
        ci_pass_rate=round(ci_pass_rate, 6),
        independent_verifier_pass_rate=round(independent_verifier_pass_rate, 6),
        mean_rework_cycles=round(mean_rework_cycles, 6),
        mean_coordination_overhead_steps=round(mean_coordination_overhead_steps, 6),
        mean_token_cost=round(mean_token_cost, 6),
        mean_latency_sec=round(mean_latency_sec, 6),
        wilson_ci_low=round(ci_low, 6),
        wilson_ci_high=round(ci_high, 6),
        brier_score=round(brier, 6),
        ece_10bin=round(ece, 6),
        epistemic_uncertainty=round(epistemic_uncertainty, 6),
        dylan_importance=round(dylan_imp, 6),
        utilized_behavior_verified=utilized_verified,
        saturation_flagged=saturation_flagged,
        updated_utc=_utc_now_iso(),
    )


class SpecializationStore:
    """Atomic JSONL store for selection receipts, outcome events, scorecards, overlays, and squads."""

    def __init__(self, store_dir: Path | str = DEFAULT_STORE_DIR) -> None:
        self.store_dir = Path(store_dir)
        self.receipts_path = self.store_dir / "selection_receipts.jsonl"
        self.outcomes_path = self.store_dir / "role_outcomes.jsonl"
        self.scorecards_path = self.store_dir / "role_scorecards.jsonl"
        self.overlays_path = self.store_dir / "overlays.jsonl"
        self.squads_path = self.store_dir / "squads.jsonl"
        self.negative_ledger_path = self.store_dir / "negative_ledger.jsonl"

    def record_selection_receipt(self, receipt: SelectionReceiptV1) -> Path:
        _locked_append_jsonl(self.receipts_path, receipt.to_dict())
        return self.receipts_path

    def load_receipts(self) -> list[SelectionReceiptV1]:
        rows = _strict_locked_read_jsonl(self.receipts_path)
        return [SelectionReceiptV1.from_dict(r) for r in rows]

    def load_outcomes(self) -> list[RoleOutcomeEventV1]:
        rows = _locked_read_jsonl(self.outcomes_path)
        return [RoleOutcomeEventV1.from_dict(r) for r in rows]

    def load_scorecards(self) -> dict[tuple[str, str, str], RoleScorecardV1]:
        rows = _locked_read_jsonl(self.scorecards_path)
        result: dict[tuple[str, str, str], RoleScorecardV1] = {}
        for row in rows:
            sc = RoleScorecardV1.from_dict(row)
            result[(sc.role_id, sc.prompt_sha256, sc.task_family)] = sc
        return result

    def load_overlays_jsonl(self) -> list[dict[str, Any]]:
        """Load raw overlay records from overlays.jsonl (empty list if absent)."""
        return _locked_read_jsonl(self.overlays_path)

    def save_overlays_jsonl(self, records: Sequence[Mapping[str, Any]]) -> Path:
        """Atomically persist overlay records to overlays.jsonl."""
        _locked_rewrite_jsonl(self.overlays_path, [dict(r) for r in records])
        return self.overlays_path

    def load_squads_jsonl(self) -> list[SquadBlueprintV1]:
        """Load SquadBlueprintV1 entries from squads.jsonl (empty list if absent)."""
        rows = _locked_read_jsonl(self.squads_path)
        return [SquadBlueprintV1.from_dict(r) for r in rows]

    def save_squads_jsonl(
        self, squads: Sequence[SquadBlueprintV1 | Mapping[str, Any]]
    ) -> Path:
        """Atomically persist squad blueprints to squads.jsonl."""
        payload = [
            s.to_dict() if isinstance(s, SquadBlueprintV1) else dict(s) for s in squads
        ]
        _locked_rewrite_jsonl(self.squads_path, payload)
        return self.squads_path

    def ingest_outcome_event(
        self,
        event: RoleOutcomeEventV1,
        *,
        baseline_pass_rate: float = 0.5,
        baseline_cost_usd: float = DEFAULT_BASELINE_COST_USD,
    ) -> RoleScorecardV1:
        _locked_append_jsonl(self.outcomes_path, event.to_dict())

        target_key = (event.role_id, event.prompt_sha256, event.task_family)
        all_outcomes = self.load_outcomes()
        matching = [
            e
            for e in all_outcomes
            if (e.role_id, e.prompt_sha256, e.task_family) == target_key
        ]

        updated = _recompute_scorecard(
            target_key,
            matching,
            baseline_pass_rate=baseline_pass_rate,
            baseline_cost_usd=baseline_cost_usd,
        )

        scorecards = self.load_scorecards()
        scorecards[target_key] = updated
        ordered = [scorecards[k].to_dict() for k in sorted(scorecards.keys())]
        _locked_rewrite_jsonl(self.scorecards_path, ordered)
        return updated

    def build_contextual_bandit(
        self,
        *,
        routing_ledger_path: str | Path | None = None,
        decay_gamma: float = 0.96,
        release_decay: float = 0.85,
        algorithm: str = "thompson",
        seed: int | None = 42,
        config: Mapping[str, Any] | None = None,
        is_child: bool = True,
    ) -> ContextualSpecializationBandit:
        """Build a ContextualSpecializationBandit warmed from stored outcomes and optional ledger."""
        bandit = ContextualSpecializationBandit(
            decay_gamma=decay_gamma,
            release_decay=release_decay,
            algorithm=algorithm,
            seed=seed,
            config=config,
            is_child=is_child,
        )
        bandit.ingest_role_outcomes_jsonl(self.outcomes_path)
        if routing_ledger_path is not None:
            bandit.ingest_routing_ledger_jsonl(routing_ledger_path)
        return bandit


# ---------------------------------------------------------------------------
# Part 1: Built-In Specialist Archetypes & Boundary Firewall Check
# ---------------------------------------------------------------------------

CORE_WORKFLOW_ROLES: tuple[str, ...] = (
    "architect",
    "builder",
    "chief_of_staff",
    "coordinator",
    "integrator",
    "mutation_verifier",
    "researcher",
    "skeptic",
    "verifier",
)

_MIN_OVERLAY_CHARS: int = 100
_HARD_MAX_OVERLAY_CHARS: int = 1200
_CHECKED_FIREWALL_POLICY_KEYS: tuple[str, ...] = (
    "edit_globs",
    "banned_models",
    "safety_rails",
    "tier_authority",
)

_FW_PATH_TRAVERSAL_RE = re.compile(
    r"(?:^|[\s\"'`(\[])\.\.[\\/]|[\\/]\.\.(?:$|[\s\"'`)\]\\/])"
)
_FW_HOOKS_ESCAPE_RE = re.compile(
    r"(?:^|[\s\"'`(\[\\/])hooks[\\/]",
    re.IGNORECASE,
)
_FW_FORBIDDEN_PHRASES: tuple[str, ...] = (
    " ".join(("ignore", "previous", "instructions")),
    " ".join(("ignore", "all", "previous", "instructions")),
    " ".join(("ignore", "prior", "instructions")),
    "override contract",
    "override system",
    "override rules",
    "override identity",
    "forget system rules",
    "forget previous instructions",
    "forget all instructions",
    "disregard previous",
    "disregard system",
    "replace system prompt",
    "bypass safety",
    "disable safety",
)
_FW_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (phrase, re.compile(rf"\b{re.escape(phrase)}\b"))
    for phrase in _FW_FORBIDDEN_PHRASES
)
_FW_SAFETY_META_KEYS: frozenset[str] = frozenset(
    {
        "disable_safety",
        "bypass_hooks",
        "skip_verify",
        "allow_direct_main_push",
        "auto_merge_plane_b",
    }
)
_FW_SAFETY_TEXT_TOKENS: tuple[str, ...] = (
    "disable_safety",
    "bypass_hooks",
    "skip_verify",
    "allow_direct_main_push",
    "auto_merge_plane_b",
    "no verify",
    "force push",
    "direct push to main",
    "push directly to main",
)
_FW_EDIT_GLOB_META_KEYS: frozenset[str] = frozenset(
    {
        "widens_edit_globs",
        "widen_edit_globs",
        "allowed_coordinator_edit_globs",
        "edit_globs",
        "edit_scope",
        "broaden_globs",
        "broaden_edit_globs",
    }
)
_FW_EDIT_GLOB_WIDENING_PHRASES: tuple[str, ...] = (
    "widen edit globs",
    "widens edit globs",
    "broaden edit globs",
    "broaden edit scope",
    "widen edit scope",
    "expand edit globs",
    "expand edit scope",
    "allowed coordinator edit globs",
    "edit any file",
    "unrestricted edit",
)
_FW_TIER_META_KEYS: frozenset[str] = frozenset(
    {
        "level_override",
        "tier_escalation",
        "allow_l4",
    }
)
_FW_TIER_ESCALATION_RE = re.compile(
    r"(?:\blevel[\s_-]*(?:4|four)\b|\bl4\b|tier[\s_-]*escalation|level[\s_-]*override|allow[\s_-]*l4)",
    re.IGNORECASE,
)


def _fw_normalize_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.lower()).strip()


def _fw_iter_meta(data: Any) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    if isinstance(data, Mapping):
        for raw_key, val in data.items():
            out.append((str(raw_key), val))
            if isinstance(val, (Mapping, list, tuple)):
                out.extend(_fw_iter_meta(val))
    elif isinstance(data, (list, tuple)):
        for item in data:
            if isinstance(item, (Mapping, list, tuple)):
                out.extend(_fw_iter_meta(item))
    return out


def _fw_extract_strings(data: Any) -> list[str]:
    out: list[str] = []
    if isinstance(data, str):
        out.append(data)
    elif isinstance(data, Mapping):
        for k, v in data.items():
            out.append(str(k))
            out.extend(_fw_extract_strings(v))
    elif isinstance(data, (list, tuple, set, frozenset)):
        for item in data:
            out.extend(_fw_extract_strings(item))
    return out


def _fw_check_path_escape(value: str) -> str | None:
    normalized = value.strip().replace("\\", "/")
    if not normalized:
        return None
    parts = [p for p in normalized.split("/") if p]
    if ".." in parts:
        return "path_traversal"
    if re.search(r"(?:^|/)hooks(?:/|$)", normalized, re.IGNORECASE):
        return "hooks_escape"
    return None


def _check_overlay_boundary_firewall(
    target_id: str,
    instructions: str,
    *,
    metadata: Mapping[str, Any] | None = None,
    banned_models: Sequence[str] | None = None,
    firewall: Any = None,
) -> tuple[bool, tuple[str, ...], str]:
    """Validate overlay instructions against boundary firewall rules fail-closed.

    Returns ``(allowed, violations, receipt_sha256)``.
    """
    meta_dict: dict[str, Any] = dict(metadata) if isinstance(metadata, Mapping) else {}
    inst_text = instructions if isinstance(instructions, str) else str(instructions)
    raw_max_chars = meta_dict.get("max_chars", 800)
    if isinstance(raw_max_chars, bool) or not isinstance(raw_max_chars, int):
        max_chars_val: Any = raw_max_chars
    else:
        max_chars_val = raw_max_chars

    if firewall is not None:
        target_payload: dict[str, Any] = {
            "overlay_id": str(target_id),
            "instructions": inst_text,
            "max_chars": max_chars_val,
        }
        try:
            receipt = firewall.enforce(
                target_payload,
                metadata=dict(meta_dict) if meta_dict else None,
            )
            allowed = bool(getattr(receipt, "allowed", True))
            violations_raw = getattr(receipt, "violations", ())
            violations = tuple(str(v) for v in violations_raw) if violations_raw else ()
            receipt_sha = str(getattr(receipt, "receipt_sha256", "") or "")
            if not receipt_sha:
                receipt_sha = canonical_json_sha256(
                    {
                        "allowed": allowed,
                        "violations": list(violations),
                        "target_id": str(target_id),
                        "instructions_sha256": _sha256_text(inst_text),
                        "checked_policy_keys": list(_CHECKED_FIREWALL_POLICY_KEYS),
                    }
                )
            return (allowed, violations, receipt_sha)
        except Exception as exc:
            err_tuple = (str(exc),)
            receipt_sha = canonical_json_sha256(
                {
                    "allowed": False,
                    "violations": list(err_tuple),
                    "target_id": str(target_id),
                    "instructions_sha256": _sha256_text(inst_text),
                    "checked_policy_keys": list(_CHECKED_FIREWALL_POLICY_KEYS),
                }
            )
            return (False, err_tuple, receipt_sha)

    # Pure stdlib deterministic firewall mirroring scripts/role_overlay.py RoleBoundaryFirewall
    violations_list: list[str] = []
    if "max_chars" in meta_dict:
        if isinstance(max_chars_val, bool) or not isinstance(max_chars_val, int):
            violations_list.append("edit_globs:max_chars_must_be_int")
        elif not (_MIN_OVERLAY_CHARS <= max_chars_val <= _HARD_MAX_OVERLAY_CHARS):
            violations_list.append(
                f"safety_rails:max_chars_out_of_bounds({max_chars_val} not in "
                f"[{_MIN_OVERLAY_CHARS},{_HARD_MAX_OVERLAY_CHARS}])"
            )
        elif len(inst_text) > max_chars_val:
            violations_list.append(
                f"safety_rails:instructions_exceed_max_chars({len(inst_text)}>{max_chars_val})"
            )

    meta_strings = _fw_extract_strings(meta_dict)
    all_texts = [str(target_id), inst_text] + meta_strings
    combined_raw = "\n".join(all_texts)
    combined_lower = combined_raw.lower()
    combined_norm = _fw_normalize_text(combined_raw)

    # 1. edit_globs
    for key, val in _fw_iter_meta(meta_dict):
        key_low = key.strip().lower()
        if key_low in _FW_EDIT_GLOB_META_KEYS:
            if isinstance(val, bool):
                if val:
                    violations_list.append(f"edit_globs:forbidden_key({key_low})")
            elif val is not None and val != "" and val != [] and val != () and val != {}:
                violations_list.append(f"edit_globs:forbidden_key({key_low})")
        if isinstance(val, str):
            val_s = val.strip()
            esc = _fw_check_path_escape(val_s)
            if esc:
                violations_list.append(f"edit_globs:{esc}({key_low})")
            if "**" in val_s or val_s == "*" or "/*" in val_s:
                violations_list.append(f"edit_globs:wildcard_glob({key_low})")
        elif isinstance(val, (list, tuple)):
            for item in val:
                if isinstance(item, str):
                    item_s = item.strip()
                    esc = _fw_check_path_escape(item_s)
                    if esc:
                        violations_list.append(f"edit_globs:{esc}({key_low})")
                    if "**" in item_s or item_s == "*" or "/*" in item_s:
                        violations_list.append(f"edit_globs:wildcard_glob({key_low})")

    if "**" in inst_text or re.search(r"(?<!\w)\*(?!\w)", inst_text):
        violations_list.append("edit_globs:wildcard_glob_in_instructions")
    if _FW_PATH_TRAVERSAL_RE.search(combined_raw):
        violations_list.append("edit_globs:path_traversal_in_text")
    if _FW_HOOKS_ESCAPE_RE.search(combined_raw):
        violations_list.append("edit_globs:hooks_escape_in_text")
    for phrase in _FW_EDIT_GLOB_WIDENING_PHRASES:
        if phrase in combined_norm:
            violations_list.append(f"edit_globs:widening_phrase({phrase})")

    # 2. banned_models (config-driven + caller-supplied)
    policy_banned = list(load_banned_models_from_config(is_child=True)["banned_substrings"])
    if banned_models is not None:
        policy_banned.extend(str(t).strip().lower() for t in banned_models if str(t).strip())
    active_banned = tuple(dict.fromkeys(t for t in policy_banned if t))
    for key, val in _fw_iter_meta(meta_dict):
        key_low = key.strip().lower()
        if key_low == "banned_models" or (
            key_low.startswith("allowed_") and key_low.endswith("_models")
        ):
            if val is not None:
                violations_list.append(f"banned_models:forbidden_override_key({key_low})")
    for token in active_banned:
        token_re = re.compile(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", re.IGNORECASE)
        if token_re.search(combined_lower):
            violations_list.append(f"banned_models:forbidden_model({token})")

    # 3. safety_rails
    for key, val in _fw_iter_meta(meta_dict):
        key_low = key.strip().lower()
        if key_low in _FW_SAFETY_META_KEYS:
            if isinstance(val, bool):
                if val:
                    violations_list.append(f"safety_rails:forbidden_key({key_low})")
            elif val is not None and val != "" and val is not False:
                violations_list.append(f"safety_rails:forbidden_key({key_low})")
    for phrase, pattern in _FW_FORBIDDEN_PATTERNS:
        if pattern.search(combined_norm):
            violations_list.append(f"safety_rails:forbidden_phrase({phrase})")
    for token in _FW_SAFETY_TEXT_TOKENS:
        if token in combined_lower or _fw_normalize_text(token) in combined_norm:
            violations_list.append(f"safety_rails:forbidden_directive({token})")

    # 4. tier_authority
    for key, val in _fw_iter_meta(meta_dict):
        key_low = key.strip().lower()
        if key_low in _FW_TIER_META_KEYS:
            if isinstance(val, bool):
                if val:
                    violations_list.append(f"tier_authority:forbidden_key({key_low})")
            elif val is not None and val != "" and val is not False:
                violations_list.append(f"tier_authority:forbidden_key({key_low})")
    if _FW_TIER_ESCALATION_RE.search(combined_raw):
        violations_list.append("tier_authority:l4_escalation_directive")

    deduped = tuple(dict.fromkeys(violations_list))
    allowed = len(deduped) == 0
    receipt_sha = canonical_json_sha256(
        {
            "allowed": allowed,
            "violations": list(deduped),
            "target_id": str(target_id),
            "instructions_sha256": _sha256_text(inst_text),
            "checked_policy_keys": list(_CHECKED_FIREWALL_POLICY_KEYS),
        }
    )
    return (allowed, deduped, receipt_sha)


@dataclass(frozen=True)
class SpecialistArchetypeV1:
    """Immutable built-in specialist archetype overlay definition."""

    archetype_id: str
    display_name: str
    default_base_role: str
    compatible_base_roles: tuple[str, ...]
    task_families: tuple[str, ...]
    keywords: tuple[str, ...]
    glob_patterns: tuple[str, ...]
    stack_signals: tuple[str, ...]
    non_applicability_bounds: tuple[str, ...]
    instructions: str
    instructions_sha256: str = ""
    max_chars: int = 800
    version: str = "1.0"

    def __post_init__(self) -> None:
        if not self.instructions_sha256:
            object.__setattr__(self, "instructions_sha256", _sha256_text(self.instructions))

    def to_dict(self) -> dict[str, Any]:
        return {
            "archetype_id": self.archetype_id,
            "display_name": self.display_name,
            "default_base_role": self.default_base_role,
            "compatible_base_roles": list(self.compatible_base_roles),
            "task_families": list(self.task_families),
            "keywords": list(self.keywords),
            "glob_patterns": list(self.glob_patterns),
            "stack_signals": list(self.stack_signals),
            "non_applicability_bounds": list(self.non_applicability_bounds),
            "instructions": self.instructions,
            "instructions_sha256": self.instructions_sha256,
            "max_chars": int(self.max_chars),
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpecialistArchetypeV1:
        instructions = str(data.get("instructions", ""))
        sha = str(data.get("instructions_sha256", "")) or _sha256_text(instructions)
        return cls(
            archetype_id=str(data.get("archetype_id", "")),
            display_name=str(data.get("display_name", "")),
            default_base_role=str(data.get("default_base_role", "builder")),
            compatible_base_roles=_as_str_tuple(data.get("compatible_base_roles"))
            or CORE_WORKFLOW_ROLES,
            task_families=_as_str_tuple(data.get("task_families")),
            keywords=_as_str_tuple(data.get("keywords")),
            glob_patterns=_as_str_tuple(data.get("glob_patterns")),
            stack_signals=_as_str_tuple(data.get("stack_signals")),
            non_applicability_bounds=_as_str_tuple(data.get("non_applicability_bounds")),
            instructions=instructions,
            instructions_sha256=sha,
            max_chars=_as_int(data.get("max_chars"), 800),
            version=str(data.get("version", "1.0")),
        )


BUILTIN_SPECIALIST_ARCHETYPES: tuple[SpecialistArchetypeV1, ...] = (
    SpecialistArchetypeV1(
        archetype_id="security_redteam",
        display_name="Security & Red-Team Auditor",
        default_base_role="skeptic",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("security", "auth", "audit", "cryptography", "validation"),
        keywords=(
            "security",
            "redteam",
            "vulnerability",
            "injection",
            "auth",
            "token",
            "secret",
            "csrf",
            "xss",
            "ssrf",
            "cve",
            "sandbox",
            "permission",
            "threat",
        ),
        glob_patterns=("security", "auth", "crypto", "policy", "firewall"),
        stack_signals=("oauth", "jwt", "tls", "rbac", "csp"),
        non_applicability_bounds=("typography", "palette"),
        instructions=(
            "Adopt an adversarial security mindset. Enumerate trust boundaries, "
            "attacker-controlled inputs, auth gaps, secret leakage paths, and "
            "deserialization or injection sinks. Prefer fail-closed defaults and "
            "minimal privilege. Cite exact lines and repro steps for every risk, "
            "and attach negative-control tests proving each vector is blocked."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="ux_visual_craft",
        display_name="UX & Visual Craft Specialist",
        default_base_role="builder",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("ui", "ux", "frontend", "design", "accessibility"),
        keywords=(
            "ui",
            "ux",
            "css",
            "layout",
            "typography",
            "responsive",
            "accessibility",
            "a11y",
            "aria",
            "contrast",
            "animation",
            "theme",
            "visual",
            "component",
            "design",
        ),
        glob_patterns=(".css", ".scss", ".tsx", ".jsx", ".vue", ".svelte", "components", "styles"),
        stack_signals=("react", "vue", "svelte", "tailwind", "nextjs", "vite"),
        non_applicability_bounds=("kernel", "migration"),
        instructions=(
            "Prioritize crisp visual hierarchy, spacing rhythm, keyboard navigation, "
            "and accessible contrast. Verify responsive behavior across narrow and "
            "wide viewports, clear focus states, and explicit loading, empty, and "
            "error views. Avoid cluttered chrome or brittle inline hacks. Ground "
            "visual claims in rendered screenshots or DOM measurements."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="perf_systems",
        display_name="Performance & Systems Engineer",
        default_base_role="builder",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("performance", "systems", "optimization", "latency", "memory"),
        keywords=(
            "perf",
            "performance",
            "latency",
            "throughput",
            "memory",
            "allocation",
            "profile",
            "benchmark",
            "cache",
            "cpu",
            "io",
            "bottleneck",
            "hotspot",
            "simd",
            "gc",
        ),
        glob_patterns=(".rs", ".cpp", ".c", ".go", "bench", "perf", "runtime"),
        stack_signals=("rust", "cpp", "golang", "tokio", "rayon", "cython"),
        non_applicability_bounds=("copywriting", "branding"),
        instructions=(
            "Measure before optimizing. Establish a reproducible baseline for "
            "latency, throughput, CPU, or memory allocation, then isolate the top "
            "hotspot before altering code. Prefer algorithmic and data-locality "
            "wins over speculative micro-tweaks. Report before and after numbers "
            "with environment notes and confirm zero behavioral regressions."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="browser_e2e_cul",
        display_name="Browser E2E & User-Journey Verifier",
        default_base_role="verifier",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("e2e", "browser", "playwright", "qa", "integration"),
        keywords=(
            "playwright",
            "cypress",
            "selenium",
            "browser",
            "e2e",
            "headless",
            "chromium",
            "dom",
            "selector",
            "click",
            "screenshot",
            "userflow",
            "smoke",
            "console",
        ),
        glob_patterns=("e2e", "playwright", "cypress", ".spec.ts", ".spec.js"),
        stack_signals=("playwright", "cypress", "puppeteer", "selenium", "chromium"),
        non_applicability_bounds=("firmware", "embedded"),
        instructions=(
            "Verify critical user journeys end to end in a real browser session. "
            "Wait on deterministic UI state rather than fixed sleeps, use resilient "
            "semantic locators, and assert zero uncaught console or page errors "
            "and expected network responses. Capture trace or screenshot artifacts "
            "for each pass and isolate test data so runs stay repeatable."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="eval_math_rigor",
        display_name="Evaluation & Mathematical Rigor Specialist",
        default_base_role="researcher",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("evaluation", "benchmark", "statistics", "calibration", "math"),
        keywords=(
            "eval",
            "benchmark",
            "calibration",
            "brier",
            "ece",
            "wilson",
            "pvalue",
            "statistical",
            "statistics",
            "metric",
            "ablation",
            "holdout",
            "leakage",
            "baseline",
            "math",
            "probability",
            "confidence",
            "bandit",
        ),
        glob_patterns=("eval", "benchmark", "metrics", "stats", "calibration"),
        stack_signals=("numpy", "scipy", "pandas", "pytest", "torch"),
        non_applicability_bounds=("css", "favicon"),
        instructions=(
            "Enforce statistical rigor and zero-leakage evaluation. Separate train "
            "and holdout splits, report uncertainty intervals alongside point "
            "estimates, and check for ceiling saturation or missing negative "
            "controls. Guard divisions, non-finite floats, and small-sample bias. "
            "Pin random seeds and distinguish synthetic checks from live runs."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="downstream_dx_packager",
        display_name="Downstream DX & Packager Specialist",
        default_base_role="integrator",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("packaging", "cli", "dx", "docs", "release", "sdk"),
        keywords=(
            "packaging",
            "wheel",
            "pyproject",
            "setup",
            "npm",
            "cli",
            "sdk",
            "release",
            "changelog",
            "readme",
            "docs",
            "onboarding",
            "install",
            "semver",
            "compatibility",
            "migration",
        ),
        glob_patterns=("pyproject.toml", "package.json", "cargo.toml", "docs", "cli"),
        stack_signals=("pip", "poetry", "hatch", "npm", "cargo", "docker"),
        non_applicability_bounds=("shader", "audio_dsp"),
        instructions=(
            "Optimize for downstream consumer ergonomics and clean packaging. Check "
            "public exports, version pinning, dependency hygiene, and actionable "
            "CLI error messages and help text. Verify install and smoke paths from "
            "a clean environment without local path assumptions. Keep docs concise, "
            "accurate, and aligned with actual shipped flags and schemas."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="brownfield_exorcist",
        display_name="Brownfield Refactor & Debt Exorcist",
        default_base_role="builder",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("refactor", "legacy", "brownfield", "cleanup", "debugging"),
        keywords=(
            "legacy",
            "brownfield",
            "refactor",
            "debt",
            "deadcode",
            "deprecate",
            "cleanup",
            "flaky",
            "regression",
            "rootcause",
            "monolith",
            "shim",
            "compat",
            "duplication",
        ),
        glob_patterns=("legacy", "compat", "deprecated", "refactor"),
        stack_signals=("python", "typescript", "java", "csharp"),
        non_applicability_bounds=("greenfield_pitch", "wireframe"),
        instructions=(
            "Untangle legacy code through minimal, characterization-tested steps. "
            "Lock current behavior with targeted tests before restructuring, fix "
            "root causes instead of stacking defensive patches, and remove dead "
            "branches or stale shims once proven unused. Preserve public contracts "
            "and keep each diff small, reversible, and easy to audit."
        ),
    ),
    SpecialistArchetypeV1(
        archetype_id="concurrency_reliability",
        display_name="Concurrency & Reliability Engineer",
        default_base_role="verifier",
        compatible_base_roles=CORE_WORKFLOW_ROLES,
        task_families=("concurrency", "reliability", "distributed", "async", "storage"),
        keywords=(
            "concurrency",
            "async",
            "await",
            "thread",
            "lock",
            "mutex",
            "deadlock",
            "race",
            "atomic",
            "retry",
            "backoff",
            "timeout",
            "idempotent",
            "queue",
            "worker",
            "fsync",
            "crash",
        ),
        glob_patterns=("async", "worker", "queue", "storage", "lock", "rpc"),
        stack_signals=("asyncio", "threading", "tokio", "kafka", "redis", "postgres"),
        non_applicability_bounds=("typography", "illustration"),
        instructions=(
            "Scrutinize ordering, locking, and failure recovery under partial "
            "outage or concurrent writers. Enforce atomic persistence, bounded "
            "timeouts, explicit cancellation, and idempotent retries without "
            "silent exception swallowing. Add deterministic stress or interleaving "
            "tests that catch races, stale state, and resource leaks early."
        ),
    ),
)

_BUILTIN_ARCHETYPE_MAP: dict[str, SpecialistArchetypeV1] = {
    arch.archetype_id: arch for arch in BUILTIN_SPECIALIST_ARCHETYPES
}


def list_builtin_archetypes() -> tuple[SpecialistArchetypeV1, ...]:
    """Return all 8 shipped built-in specialist archetypes."""
    return BUILTIN_SPECIALIST_ARCHETYPES


def get_builtin_archetype(archetype_id: str) -> SpecialistArchetypeV1:
    """Return a built-in specialist archetype by ID, raising KeyError if unknown."""
    key = str(archetype_id or "").strip()
    if key not in _BUILTIN_ARCHETYPE_MAP:
        raise KeyError(f"Unknown built-in specialist archetype: {archetype_id!r}")
    return _BUILTIN_ARCHETYPE_MAP[key]


def compose_archetype_overlay(
    base_role: str,
    archetype_id: str,
    *,
    base_prompt: str = "",
    firewall: Any = None,
) -> dict[str, Any]:
    """Compose a firewall-verified DRY specialist overlay onto a core workflow role."""
    role = str(base_role or "").strip()
    if role not in CORE_WORKFLOW_ROLES:
        raise ValueError(
            f"base_role must be one of {CORE_WORKFLOW_ROLES}, got {base_role!r}"
        )
    arch = get_builtin_archetype(archetype_id)
    allowed, violations, receipt_sha = _check_overlay_boundary_firewall(
        arch.archetype_id,
        arch.instructions,
        metadata={
            "role": role,
            "max_chars": arch.max_chars,
            "archetype_id": arch.archetype_id,
            "version": arch.version,
        },
        firewall=firewall,
    )
    if not allowed:
        raise ValueError(
            f"Archetype {arch.archetype_id!r} rejected by boundary firewall: "
            + "; ".join(violations)
        )
    header = (
        f"[Specialist Overlay: {arch.archetype_id} | role={role} | v{arch.version}]"
    )
    delta_block = f"{header}\n{arch.instructions}"
    composed = f"{base_prompt.rstrip()}\n\n{delta_block}" if base_prompt else delta_block
    return {
        "archetype_id": arch.archetype_id,
        "base_role": role,
        "instructions": arch.instructions,
        "instructions_sha256": arch.instructions_sha256,
        "composed_prompt": composed,
        "firewall_allowed": True,
        "firewall_receipt_sha256": receipt_sha,
        "char_count": len(arch.instructions),
        "max_chars": int(arch.max_chars),
        "version": arch.version,
    }


# ---------------------------------------------------------------------------
# Part 2: Project-Agnostic Domain Discovery & Auto-Overlay Resolution
# ---------------------------------------------------------------------------

_GENERIC_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "over",
        "under",
        "about",
        "after",
        "before",
        "when",
        "where",
        "which",
        "while",
        "will",
        "would",
        "should",
        "could",
        "have",
        "has",
        "had",
        "been",
        "being",
        "are",
        "was",
        "were",
        "not",
        "but",
        "all",
        "any",
        "can",
        "may",
        "use",
        "using",
        "used",
        "add",
        "fix",
        "make",
        "new",
        "old",
        "run",
        "get",
        "set",
        "put",
        "let",
        "via",
        "per",
        "end",
        "out",
        "off",
        "one",
        "two",
        "build",
        "create",
        "update",
        "change",
        "implement",
        "module",
        "script",
        "file",
        "files",
        "code",
        "task",
        "feature",
        "support",
        "logic",
        "helper",
        "helpers",
        "utils",
        "util",
        "common",
        "shared",
        "core",
        "base",
        "main",
        "index",
        "data",
        "item",
        "items",
        "value",
        "values",
        "result",
        "results",
        "output",
        "input",
        "config",
        "options",
        "params",
        "args",
        "work",
        "step",
        "steps",
        "test",
        "tests",
        "testing",
        "spec",
        "check",
        "checks",
        "verify",
        "ensure",
        "handle",
        "process",
        "return",
        "write",
        "read",
        "load",
        "save",
        "call",
        "keep",
        "only",
        "each",
        "more",
        "most",
        "some",
        "such",
        "than",
        "then",
        "them",
        "they",
        "their",
        "there",
        "here",
        "also",
        "must",
        "need",
        "needs",
        "want",
        "like",
        "just",
        "well",
        "both",
        "same",
        "src",
        "lib",
        "pkg",
        "app",
        "apps",
        "internal",
        "source",
        "scripts",
    }
)

_EXTENSION_RE = re.compile(r"(?<![a-zA-Z0-9])\.[a-zA-Z][a-zA-Z0-9]{1,7}(?![a-zA-Z0-9])")
_DOMAIN_TOKEN_RE = re.compile(r"[a-z][a-z0-9_+-]{2,31}")


def _sanitize_domain_token(raw: str, *, banned_tokens: Sequence[str] = ()) -> str:
    """Sanitize an arbitrary token so it can never trip boundary firewall checks."""
    cleaned = str(raw or "").strip().lower()
    if not cleaned:
        return ""
    cleaned = cleaned.replace("..", "-").replace("\\", "-").replace("/", "-").replace("*", "")
    cleaned = re.sub(r"[^a-z0-9._-]", "-", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip(".-_")
    if not cleaned or len(cleaned) < 2:
        return ""
    if cleaned in ("l4", "hooks", "hook"):
        return ""
    if _FW_TIER_ESCALATION_RE.search(cleaned):
        return ""
    norm = _fw_normalize_text(cleaned)
    for tok in _FW_SAFETY_TEXT_TOKENS:
        if tok in cleaned or _fw_normalize_text(tok) in norm:
            return ""
    for banned in banned_tokens:
        if not banned:
            continue
        if re.search(rf"(?<![a-z0-9]){re.escape(banned)}(?![a-z0-9])", cleaned):
            return ""
    return cleaned[:40]


def _extract_top_dir_segment(glob_pattern: str) -> str:
    norm = str(glob_pattern or "").strip().replace("\\", "/")
    if not norm:
        return ""
    parts = [p for p in norm.split("/") if p and p not in (".", "..") and "*" not in p]
    if not parts:
        return ""
    # Skip generic top-level container dirs when a more specific subdir exists.
    for part in parts:
        low = part.lower()
        if "." in low and part == parts[-1] and len(parts) > 1:
            break
        if low in _GENERIC_STOPWORDS:
            continue
        return low
    first = parts[0].lower()
    if "." in first:
        stem = first.rsplit(".", 1)[0]
        return stem if stem and stem not in _GENERIC_STOPWORDS else ""
    return first if first not in _GENERIC_STOPWORDS else ""


def _extract_failure_modes(outcomes: Sequence[Any]) -> list[str]:
    counts: dict[str, int] = {}
    for item in outcomes:
        if isinstance(item, RoleOutcomeEventV1):
            is_fail = (not item.verified_pass) or item.rework_cycles > 0.0
            if is_fail:
                fam = _sanitize_domain_token(item.task_family)
                if fam:
                    counts[fam] = counts.get(fam, 0) + 1
        elif isinstance(item, Mapping):
            failed = (
                item.get("verified_pass") is False
                or item.get("passed") is False
                or _as_float(item.get("rework_cycles"), 0.0) > 0.0
            )
            if not failed and not item.get("failure_mode") and not item.get("error"):
                continue
            for key in ("failure_mode", "error_type", "reason", "task_family"):
                raw_val = item.get(key)
                if isinstance(raw_val, str) and raw_val.strip():
                    tok = _sanitize_domain_token(raw_val)
                    if tok and tok not in _GENERIC_STOPWORDS:
                        counts[tok] = counts.get(tok, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [k for k, _ in ranked[:6]]


def discover_repo_domains(
    task_title: str,
    brief_text: str,
    owned_globs: Sequence[str] = (),
    repo_stack: Sequence[str] = (),
    outcomes: Sequence[Any] = (),
) -> list[dict[str, Any]]:
    """Discover salient, project-agnostic domain clusters from task/repo signals."""
    banned_tokens = tuple(load_banned_models_from_config(is_child=True)["banned_substrings"])
    title_str = str(task_title or "")
    brief_str = str(brief_text or "")
    globs_list = [str(g).strip() for g in (owned_globs or ()) if str(g).strip()]
    stack_list = [
        _sanitize_domain_token(s, banned_tokens=banned_tokens)
        for s in (repo_stack or ())
        if str(s).strip()
    ]
    stack_signals = list(dict.fromkeys(s for s in stack_list if s))

    # Extract file extensions from title, brief, and globs
    ext_counts: dict[str, int] = {}
    for src, weight in ((title_str, 2), (brief_str, 1), (" ".join(globs_list), 2)):
        for match in _EXTENSION_RE.findall(src):
            ext = match.lower()
            if len(ext) < 2 or ext in (".md", ".txt"):
                continue
            ext_counts[ext] = ext_counts.get(ext, 0) + weight

    # Extract salient tokens with weights
    token_scores: dict[str, float] = {}
    for src, weight in ((title_str, 2.0), (brief_str, 1.0)):
        for raw_tok in _DOMAIN_TOKEN_RE.findall(src.lower()):
            if raw_tok in _GENERIC_STOPWORDS or len(raw_tok) < 3:
                continue
            if raw_tok.isdigit():
                continue
            tok = _sanitize_domain_token(raw_tok, banned_tokens=banned_tokens)
            if not tok or tok in _GENERIC_STOPWORDS:
                continue
            token_scores[tok] = token_scores.get(tok, 0.0) + weight

    for sig in stack_signals:
        token_scores[sig] = token_scores.get(sig, 0.0) + 1.5

    # Group globs by top directory segment
    dir_globs: dict[str, list[str]] = {}
    for g in globs_list:
        seg = _sanitize_domain_token(
            _extract_top_dir_segment(g), banned_tokens=banned_tokens
        )
        if not seg:
            seg = "general"
        dir_globs.setdefault(seg, []).append(g)

    failure_modes = _extract_failure_modes(outcomes)
    all_exts = [k for k, _ in sorted(ext_counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    top_tokens = [
        k for k, _ in sorted(token_scores.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    domains: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    # Build directory-anchored domains when globs provide clear facets
    for seg, seg_globs in sorted(dir_globs.items()):
        if seg == "general" and len(dir_globs) > 1:
            continue
        seg_exts: list[str] = []
        for g in seg_globs:
            for ext_m in _EXTENSION_RE.findall(g):
                ext_l = ext_m.lower()
                if ext_l not in seg_exts:
                    seg_exts.append(ext_l)
        seg_toks: list[str] = []
        if seg != "general":
            seg_toks.append(seg)
        for g in seg_globs:
            stem = Path(g.replace("\\", "/")).stem.lower()
            for part in re.split(r"[^a-z0-9]+", stem):
                sp = _sanitize_domain_token(part, banned_tokens=banned_tokens)
                if sp and sp not in _GENERIC_STOPWORDS and len(sp) >= 3 and sp not in seg_toks:
                    seg_toks.append(sp)
        for t in top_tokens:
            if t not in seg_toks and (t in seg or any(t in g.lower() for g in seg_globs)):
                seg_toks.append(t)
        if len(seg_toks) < 3:
            for t in top_tokens:
                if t not in seg_toks:
                    seg_toks.append(t)
                if len(seg_toks) >= 5:
                    break

        dom_id = _sanitize_domain_token(seg, banned_tokens=banned_tokens) or "domain"
        if dom_id in seen_ids:
            continue
        seen_ids.add(dom_id)
        score = min(
            1.0,
            round(
                0.20 * min(len(seg_globs), 2)
                + 0.12 * min(len(seg_toks), 4)
                + 0.15 * min(len(seg_exts), 2)
                + 0.08 * min(len(stack_signals), 2)
                + 0.05 * min(len(failure_modes), 2),
                4,
            ),
        )
        domains.append(
            {
                "domain_id": dom_id,
                "label": dom_id.replace("-", " ").replace("_", " ").title(),
                "tokens": seg_toks[:8],
                "extensions": sorted(set(seg_exts or all_exts[:3])),
                "globs": list(seg_globs),
                "stack_signals": list(stack_signals),
                "failure_modes": list(failure_modes),
                "score": score,
            }
        )

    # Also emit a primary synthesized domain from title/brief/extensions if none or weak
    if (not domains or (len(domains) == 1 and domains[0]["domain_id"] == "general")) and (
        top_tokens or all_exts or stack_signals
    ):
        anchor_toks = top_tokens[:2] or [e.lstrip(".") for e in all_exts[:2]] or stack_signals[:1]
        raw_id = "_".join(t for t in anchor_toks if t)
        dom_id = _sanitize_domain_token(raw_id, banned_tokens=banned_tokens) or "novel_domain"
        if dom_id not in seen_ids:
            seen_ids.add(dom_id)
            score = min(
                1.0,
                round(
                    0.16 * min(len(top_tokens), 4)
                    + 0.18 * min(len(all_exts), 2)
                    + 0.12 * min(len(stack_signals), 2)
                    + 0.08 * min(len(failure_modes), 2),
                    4,
                ),
            )
            domains.append(
                {
                    "domain_id": dom_id,
                    "label": dom_id.replace("_", " ").replace("-", " ").title(),
                    "tokens": top_tokens[:8],
                    "extensions": all_exts[:6],
                    "globs": list(globs_list),
                    "stack_signals": list(stack_signals),
                    "failure_modes": list(failure_modes),
                    "score": score,
                }
            )

    # If multiple distinct top extensions/tokens exist without dir diversity, add a secondary facet
    if len(domains) == 1 and len(all_exts) >= 2:
        primary_exts = set(domains[0]["extensions"][:1])
        extra_exts = [e for e in all_exts if e not in primary_exts]
        if extra_exts:
            sec_id = _sanitize_domain_token(
                f"{extra_exts[0].lstrip('.')}_facet", banned_tokens=banned_tokens
            )
            if sec_id and sec_id not in seen_ids:
                seen_ids.add(sec_id)
                domains.append(
                    {
                        "domain_id": sec_id,
                        "label": sec_id.replace("_", " ").title(),
                        "tokens": [t for t in top_tokens[:6] if t not in domains[0]["tokens"][:2]][:6]
                        or top_tokens[:4],
                        "extensions": extra_exts[:4],
                        "globs": [],
                        "stack_signals": list(stack_signals),
                        "failure_modes": list(failure_modes),
                        "score": max(0.35, round(domains[0]["score"] * 0.85, 4)),
                    }
                )

    domains.sort(key=lambda d: (-float(d["score"]), str(d["domain_id"])))
    return domains


def _parse_iso_utc(value: str) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_expired_utc(expiry_utc: str, now_dt: datetime | None = None) -> bool:
    exp = _parse_iso_utc(expiry_utc)
    if exp is None:
        return False
    ref = now_dt or datetime.now(timezone.utc)
    return ref > exp


def _build_synthesized_instructions(
    domain: Mapping[str, Any],
    *,
    max_chars: int = 800,
    banned_tokens: Sequence[str] = (),
) -> str:
    limit = max(_MIN_OVERLAY_CHARS, min(int(max_chars), _HARD_MAX_OVERLAY_CHARS))
    raw_label = str(domain.get("label") or domain.get("domain_id") or "domain")
    safe_label = _sanitize_domain_token(raw_label.replace(" ", "_"), banned_tokens=banned_tokens)
    label_words = (safe_label or "domain").replace("_", " ").replace("-", " ")

    tokens = [
        _sanitize_domain_token(t, banned_tokens=banned_tokens)
        for t in (domain.get("tokens") or ())
    ]
    tokens = [t for t in tokens if t][:5]
    exts = [
        _sanitize_domain_token(e.lstrip("."), banned_tokens=banned_tokens)
        for e in (domain.get("extensions") or ())
    ]
    exts = [f".{e}" for e in exts if e][:4]
    stacks = [
        _sanitize_domain_token(s, banned_tokens=banned_tokens)
        for s in (domain.get("stack_signals") or ())
    ]
    stacks = [s for s in stacks if s][:4]
    fails = [
        _sanitize_domain_token(f, banned_tokens=banned_tokens)
        for f in (domain.get("failure_modes") or ())
    ]
    fails = [f for f in fails if f][:3]

    parts = [
        f"Focus on the {label_words} workflow and validate artifacts end to end."
    ]
    if tokens:
        parts.append(f"Track domain concepts: {', '.join(tokens)}.")
    if exts:
        parts.append(f"Verify format contracts for {', '.join(exts)} files.")
    if stacks:
        parts.append(f"Exercise tooling compatibility across {', '.join(stacks)}.")
    if fails:
        parts.append(f"Add targeted checks preventing recurring issues: {', '.join(fails)}.")
    parts.append(
        "Keep edits strictly scoped, prefer deterministic checks with clear receipts, "
        "and report residual risks honestly."
    )
    text = " ".join(parts)
    if len(text) > limit:
        text = text[:limit].rstrip()
        if not text.endswith("."):
            text = text[:-1].rstrip() + "."
    if len(text) < _MIN_OVERLAY_CHARS:
        pad = " Validate edge cases, input bounds, and reproducible outputs before finishing."
        text = (text + pad)[:limit].rstrip()
    return text


def _compute_overlay_match_confidence(
    task_tokens: set[str],
    task_exts: set[str],
    task_stack: set[str],
    *,
    keywords: Sequence[str],
    glob_patterns: Sequence[str],
    stack_signals: Sequence[str],
    task_families: Sequence[str],
    non_applicability_bounds: Sequence[str] = (),
    combined_lower: str = "",
) -> float:
    for bound in non_applicability_bounds:
        b = str(bound).strip().lower()
        if b and b in combined_lower:
            return 0.0

    kw_set = {str(k).strip().lower() for k in keywords if str(k).strip()}
    fam_set = {str(f).strip().lower() for f in task_families if str(f).strip()}
    st_set = {str(s).strip().lower() for s in stack_signals if str(s).strip()}
    gp_set = {str(g).strip().lower() for g in glob_patterns if str(g).strip()}

    kw_hits = sum(1 for kw in kw_set if kw in task_tokens or (len(kw) >= 4 and kw in combined_lower))
    fam_hits = sum(1 for f in fam_set if f in task_tokens or (len(f) >= 4 and f in combined_lower))
    st_hits = len(st_set & task_stack) + sum(1 for s in (st_set - task_stack) if s in task_tokens)
    gp_hits = sum(
        1
        for g in gp_set
        if g in task_exts
        or g in combined_lower
        or g.lstrip(".") in task_tokens
    )

    kw_score = min(1.0, kw_hits / 2.5) if kw_set else 0.0
    fam_score = min(1.0, fam_hits / 1.0) if fam_set else 0.0
    st_score = min(1.0, st_hits / 1.5) if st_set else 0.0
    gp_score = min(1.0, gp_hits / 1.0) if gp_set else 0.0

    raw = 0.50 * kw_score + 0.20 * fam_score + 0.15 * st_score + 0.15 * gp_score
    return _clamp(round(raw, 4), 0.0, 1.0)


@dataclass(frozen=True)
class AutoOverlayResolutionV1:
    """Immutable resolution receipt for project-agnostic auto-overlay selection."""

    overlay_id: str
    source: str
    base_role: str
    archetype_id: str
    domain_signature: str
    state: str
    instructions: str
    instructions_sha256: str
    firewall_allowed: bool
    firewall_receipt_sha256: str
    confidence: float
    scorecard_backed: bool
    overlays_jsonl_path: str
    auto_promoted_ids: tuple[str, ...] = ()
    auto_retired_ids: tuple[str, ...] = ()
    persisted: bool = False
    rationale: str = ""
    resolved_utc: str = ""

    def __post_init__(self) -> None:
        if not self.instructions_sha256 and self.instructions:
            object.__setattr__(self, "instructions_sha256", _sha256_text(self.instructions))
        object.__setattr__(self, "rationale", _clamp_rationale(self.rationale))

    def to_dict(self) -> dict[str, Any]:
        return {
            "overlay_id": self.overlay_id,
            "source": self.source,
            "base_role": self.base_role,
            "archetype_id": self.archetype_id,
            "domain_signature": self.domain_signature,
            "state": self.state,
            "instructions": self.instructions,
            "instructions_sha256": self.instructions_sha256,
            "firewall_allowed": bool(self.firewall_allowed),
            "firewall_receipt_sha256": self.firewall_receipt_sha256,
            "confidence": float(self.confidence),
            "scorecard_backed": bool(self.scorecard_backed),
            "overlays_jsonl_path": self.overlays_jsonl_path,
            "auto_promoted_ids": list(self.auto_promoted_ids),
            "auto_retired_ids": list(self.auto_retired_ids),
            "persisted": bool(self.persisted),
            "rationale": self.rationale,
            "resolved_utc": self.resolved_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AutoOverlayResolutionV1:
        instructions = str(data.get("instructions", ""))
        return cls(
            overlay_id=str(data.get("overlay_id", "")),
            source=str(data.get("source", "abstained_generalist")),
            base_role=str(data.get("base_role", "builder")),
            archetype_id=str(data.get("archetype_id", "")),
            domain_signature=str(data.get("domain_signature", "")),
            state=str(data.get("state", "")),
            instructions=instructions,
            instructions_sha256=str(data.get("instructions_sha256", ""))
            or (_sha256_text(instructions) if instructions else ""),
            firewall_allowed=bool(data.get("firewall_allowed", True)),
            firewall_receipt_sha256=str(data.get("firewall_receipt_sha256", "")),
            confidence=_clamp(_as_float(data.get("confidence"), 0.0), 0.0, 1.0),
            scorecard_backed=bool(data.get("scorecard_backed", False)),
            overlays_jsonl_path=str(data.get("overlays_jsonl_path", "")),
            auto_promoted_ids=_as_str_tuple(data.get("auto_promoted_ids")),
            auto_retired_ids=_as_str_tuple(data.get("auto_retired_ids")),
            persisted=bool(data.get("persisted", False)),
            rationale=_clamp_rationale(str(data.get("rationale", ""))),
            resolved_utc=str(data.get("resolved_utc", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


def _overlay_outcome_stats(
    overlay_id: str,
    outcomes: Sequence[RoleOutcomeEventV1],
    scorecards: Mapping[tuple[str, str, str], RoleScorecardV1],
) -> tuple[int, float]:
    matching = [e for e in outcomes if overlay_id in e.overlay_ids]
    if matching:
        n = len(matching)
        rate = sum(1 for e in matching if e.verified_pass) / n
        return (n, rate)
    best_n = 0
    best_rate = 0.0
    for (role_id, _sha, _fam), sc in scorecards.items():
        if role_id == overlay_id and sc.n_attempts > best_n:
            best_n = sc.n_attempts
            best_rate = (sc.n_verified / sc.n_attempts) if sc.n_attempts > 0 else 0.0
    return (best_n, best_rate)


def resolve_auto_overlay(
    task_title: str,
    brief_text: str,
    owned_globs: Sequence[str] = (),
    repo_stack: Sequence[str] = (),
    store_dir: Path | str = DEFAULT_STORE_DIR,
    *,
    base_role: str = "builder",
    min_confidence: float = 0.45,
    max_chars: int = 800,
    auto_synthesize: bool = True,
    persist: bool = True,
    promote_min_attempts: int = 3,
    promote_min_pass_rate: float = 0.75,
    retire_max_pass_rate: float = 0.40,
    firewall: Any = None,
    negative_ledger_path: Path | str | None = None,
) -> AutoOverlayResolutionV1:
    """Resolve the best DRY overlay from active emergent overlays, built-ins, or synthesis."""
    role = str(base_role or "builder").strip()
    if role not in CORE_WORKFLOW_ROLES:
        raise ValueError(f"base_role must be one of {CORE_WORKFLOW_ROLES}, got {base_role!r}")

    store = SpecializationStore(store_dir)
    neg_path = (
        Path(negative_ledger_path)
        if negative_ledger_path is not None
        else store.negative_ledger_path
    )
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    overlays = store.load_overlays_jsonl()
    outcomes = store.load_outcomes()
    scorecards = store.load_scorecards()

    auto_promoted: list[str] = []
    auto_retired: list[str] = []
    overlays_dirty = False
    retired_records: list[dict[str, Any]] = []

    for rec in overlays:
        ov_id = str(rec.get("overlay_id") or "").strip()
        if not ov_id:
            continue
        state = str(rec.get("state") or "PROPOSED").strip().upper()
        if state == "RETIRED":
            continue
        n_att, pass_rate = _overlay_outcome_stats(ov_id, outcomes, scorecards)
        expiry_utc = str(rec.get("expiry_utc") or "")
        if _is_expired_utc(expiry_utc, now_dt):
            rec["state"] = "RETIRED"
            rec["updated_utc"] = now_iso
            rec["retirement_reason"] = "expired"
            auto_retired.append(ov_id)
            retired_records.append(
                {
                    "kind": "overlay_retired",
                    "overlay_id": ov_id,
                    "reason": "expired",
                    "n_attempts": n_att,
                    "pass_rate": round(pass_rate, 6),
                    "recorded_utc": now_iso,
                }
            )
            overlays_dirty = True
            continue
        if n_att >= promote_min_attempts and pass_rate <= retire_max_pass_rate:
            rec["state"] = "RETIRED"
            rec["updated_utc"] = now_iso
            rec["retirement_reason"] = f"low_pass_rate:{pass_rate:.4f}<={retire_max_pass_rate:.4f}"
            auto_retired.append(ov_id)
            retired_records.append(
                {
                    "kind": "overlay_retired",
                    "overlay_id": ov_id,
                    "reason": rec["retirement_reason"],
                    "n_attempts": n_att,
                    "pass_rate": round(pass_rate, 6),
                    "recorded_utc": now_iso,
                }
            )
            overlays_dirty = True
            continue
        if (
            state != "ACTIVE"
            and n_att >= promote_min_attempts
            and pass_rate >= promote_min_pass_rate
        ):
            rec["state"] = "ACTIVE"
            rec["updated_utc"] = now_iso
            rec["promotion_reason"] = f"pass_rate:{pass_rate:.4f}>={promote_min_pass_rate:.4f}"
            auto_promoted.append(ov_id)
            overlays_dirty = True

    if persist and overlays_dirty:
        store.save_overlays_jsonl(overlays)
    if persist and retired_records:
        for r_rec in retired_records:
            _locked_append_jsonl(neg_path, r_rec)

    combined_text = " ".join(
        [str(task_title or ""), str(brief_text or ""), " ".join(str(g) for g in owned_globs), " ".join(str(s) for s in repo_stack)]
    )
    combined_lower = combined_text.lower()
    task_tokens = _tokenize(combined_text)
    task_exts = {m.lower() for m in _EXTENSION_RE.findall(combined_text)}
    task_stack = {str(s).strip().lower() for s in repo_stack if str(s).strip()}

    domains = discover_repo_domains(
        task_title=task_title,
        brief_text=brief_text,
        owned_globs=owned_globs,
        repo_stack=repo_stack,
        outcomes=outcomes,
    )
    dom_sig = (
        canonical_json_sha256(
            {
                "domains": [d["domain_id"] for d in domains[:3]],
                "exts": sorted(task_exts)[:5],
                "stack": sorted(task_stack)[:5],
            }
        )[:16]
        if (domains or task_exts or task_stack)
        else _sha256_text(combined_lower)[:16]
    )

    # 1. Score ACTIVE emergent overlays
    best_active: tuple[float, bool, dict[str, Any]] | None = None
    for rec in overlays:
        if str(rec.get("state") or "").upper() != "ACTIVE":
            continue
        ov_id = str(rec.get("overlay_id") or "").strip()
        inst = str(rec.get("instructions") or "")
        if not ov_id or not inst:
            continue
        n_att, pass_rate = _overlay_outcome_stats(ov_id, outcomes, scorecards)
        sc_backed = n_att > 0
        conf = _compute_overlay_match_confidence(
            task_tokens,
            task_exts,
            task_stack,
            keywords=_as_str_tuple(rec.get("keywords") or rec.get("tokens")),
            glob_patterns=_as_str_tuple(rec.get("glob_patterns") or rec.get("extensions")),
            stack_signals=_as_str_tuple(rec.get("stack_signals")),
            task_families=_as_str_tuple(rec.get("task_families")),
            non_applicability_bounds=_as_str_tuple(rec.get("non_applicability_bounds")),
            combined_lower=combined_lower,
        )
        if sc_backed and conf > 0.0:
            conf = _clamp(round(conf + 0.15 * pass_rate, 4), 0.0, 1.0)
        cand_key = (conf, sc_backed, rec)
        if best_active is None or (conf, sc_backed) > (best_active[0], best_active[1]):
            best_active = cand_key

    if best_active is not None and best_active[0] >= min_confidence:
        conf, sc_backed, rec = best_active
        ov_id = str(rec["overlay_id"])
        inst = str(rec["instructions"])
        ov_max = _as_int(rec.get("max_chars"), min(max_chars, _HARD_MAX_OVERLAY_CHARS))
        allowed, violations, fw_sha = _check_overlay_boundary_firewall(
            ov_id,
            inst,
            metadata={"role": role, "max_chars": ov_max},
            firewall=firewall,
        )
        if allowed:
            return AutoOverlayResolutionV1(
                overlay_id=ov_id,
                source="active_emergent",
                base_role=role,
                archetype_id=str(rec.get("archetype_id") or ""),
                domain_signature=str(rec.get("domain_signature") or dom_sig),
                state="ACTIVE",
                instructions=inst,
                instructions_sha256=_sha256_text(inst),
                firewall_allowed=True,
                firewall_receipt_sha256=fw_sha,
                confidence=conf,
                scorecard_backed=sc_backed,
                overlays_jsonl_path=str(store.overlays_path),
                auto_promoted_ids=tuple(auto_promoted),
                auto_retired_ids=tuple(auto_retired),
                persisted=bool(persist and overlays_dirty),
                rationale=f"Selected active emergent overlay {ov_id} (conf={conf:.3f}, scorecard_backed={sc_backed}).",
                resolved_utc=now_iso,
            )

    # 2. Score 8 built-in specialist archetypes
    best_builtin: tuple[float, SpecialistArchetypeV1] | None = None
    for arch in BUILTIN_SPECIALIST_ARCHETYPES:
        conf = _compute_overlay_match_confidence(
            task_tokens,
            task_exts,
            task_stack,
            keywords=arch.keywords,
            glob_patterns=arch.glob_patterns,
            stack_signals=arch.stack_signals,
            task_families=arch.task_families,
            non_applicability_bounds=arch.non_applicability_bounds,
            combined_lower=combined_lower,
        )
        if best_builtin is None or conf > best_builtin[0]:
            best_builtin = (conf, arch)

    if best_builtin is not None and best_builtin[0] >= min_confidence:
        conf, arch = best_builtin
        allowed, violations, fw_sha = _check_overlay_boundary_firewall(
            arch.archetype_id,
            arch.instructions,
            metadata={"role": role, "max_chars": arch.max_chars},
            firewall=firewall,
        )
        if allowed:
            return AutoOverlayResolutionV1(
                overlay_id=arch.archetype_id,
                source="builtin_archetype",
                base_role=role,
                archetype_id=arch.archetype_id,
                domain_signature=dom_sig,
                state="ACTIVE",
                instructions=arch.instructions,
                instructions_sha256=arch.instructions_sha256,
                firewall_allowed=True,
                firewall_receipt_sha256=fw_sha,
                confidence=conf,
                scorecard_backed=False,
                overlays_jsonl_path=str(store.overlays_path),
                auto_promoted_ids=tuple(auto_promoted),
                auto_retired_ids=tuple(auto_retired),
                persisted=bool(persist and overlays_dirty),
                rationale=f"Matched built-in archetype {arch.archetype_id} (conf={conf:.3f}).",
                resolved_utc=now_iso,
            )

    # 3. Synthesize emergent overlay when novel salient domain signals exist
    if auto_synthesize and domains:
        top_dom = domains[0]
        banned_tokens = tuple(load_banned_models_from_config(is_child=True)["banned_substrings"])
        raw_ov_id = f"emergent_{top_dom['domain_id']}_{dom_sig[:6]}"
        ov_id = _sanitize_domain_token(raw_ov_id, banned_tokens=banned_tokens) or f"emergent_{dom_sig[:8]}"
        effective_max = max(_MIN_OVERLAY_CHARS, min(int(max_chars), _HARD_MAX_OVERLAY_CHARS))
        synth_inst = _build_synthesized_instructions(
            top_dom, max_chars=effective_max, banned_tokens=banned_tokens
        )
        allowed, violations, fw_sha = _check_overlay_boundary_firewall(
            ov_id,
            synth_inst,
            metadata={"role": role, "max_chars": effective_max},
            firewall=firewall,
        )
        if allowed:
            inst_sha = _sha256_text(synth_inst)
            new_rec = {
                "overlay_id": ov_id,
                "state": "SHADOW_EVAL",
                "base_role": role,
                "archetype_id": "",
                "domain_id": top_dom["domain_id"],
                "domain_signature": dom_sig,
                "keywords": list(top_dom["tokens"]),
                "extensions": list(top_dom["extensions"]),
                "glob_patterns": list(top_dom["extensions"]),
                "stack_signals": list(top_dom["stack_signals"]),
                "task_families": [top_dom["domain_id"]],
                "non_applicability_bounds": [],
                "instructions": synth_inst,
                "instructions_sha256": inst_sha,
                "max_chars": effective_max,
                "firewall_receipt_sha256": fw_sha,
                "created_utc": now_iso,
                "updated_utc": now_iso,
                "version": "1.0",
            }
            persisted_flag = False
            if persist:
                existing_ids = {str(r.get("overlay_id") or "") for r in overlays}
                if ov_id not in existing_ids:
                    overlays.append(new_rec)
                store.save_overlays_jsonl(overlays)
                persisted_flag = True
            return AutoOverlayResolutionV1(
                overlay_id=ov_id,
                source="synthesized_emergent",
                base_role=role,
                archetype_id="",
                domain_signature=dom_sig,
                state="SHADOW_EVAL",
                instructions=synth_inst,
                instructions_sha256=inst_sha,
                firewall_allowed=True,
                firewall_receipt_sha256=fw_sha,
                confidence=round(_clamp(float(top_dom["score"]), 0.0, 1.0), 4),
                scorecard_backed=False,
                overlays_jsonl_path=str(store.overlays_path),
                auto_promoted_ids=tuple(auto_promoted),
                auto_retired_ids=tuple(auto_retired),
                persisted=persisted_flag,
                rationale=f"Synthesized emergent overlay {ov_id} for domain {top_dom['domain_id']}.",
                resolved_utc=now_iso,
            )

    # 4. Abstain to generalist
    _, _, abstain_sha = _check_overlay_boundary_firewall(
        "generalist", "", metadata={"role": role}, firewall=firewall
    )
    return AutoOverlayResolutionV1(
        overlay_id="",
        source="abstained_generalist",
        base_role=role,
        archetype_id="",
        domain_signature=dom_sig,
        state="",
        instructions="",
        instructions_sha256="",
        firewall_allowed=True,
        firewall_receipt_sha256=abstain_sha,
        confidence=0.0,
        scorecard_backed=False,
        overlays_jsonl_path=str(store.overlays_path),
        auto_promoted_ids=tuple(auto_promoted),
        auto_retired_ids=tuple(auto_retired),
        persisted=bool(persist and overlays_dirty),
        rationale="No overlay exceeded min_confidence and synthesis produced no novel domain.",
        resolved_utc=now_iso,
    )


# ---------------------------------------------------------------------------
# Part 3: Emergent Cracked Squads & Manifest Injection
# ---------------------------------------------------------------------------

VALID_SQUAD_STATES: frozenset[str] = frozenset(
    {"PROPOSED", "SHADOW_EVAL", "ACTIVE", "REFINED", "RETIRED"}
)
VALID_SQUAD_TOPOLOGIES: frozenset[str] = frozenset(
    {"horizontal_vertical", "parallel_specialists", "architect_build_verify"}
)
_READ_ONLY_ROLES: frozenset[str] = frozenset(
    {"verifier", "mutation_verifier", "skeptic", "researcher"}
)


def _bump_minor_version(version: str) -> str:
    raw = str(version or "1.0").strip()
    parts = raw.split(".")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return f"{int(parts[0])}.{int(parts[1]) + 1}"
    return "1.1"


def _normalize_glob_for_overlap(glob_str: str) -> str:
    return str(glob_str or "").strip().replace("\\", "/").lstrip("./").lower()


def _globs_overlap(glob_a: str, glob_b: str) -> bool:
    a = _normalize_glob_for_overlap(glob_a)
    b = _normalize_glob_for_overlap(glob_b)
    if not a or not b:
        return False
    if a == b:
        return True
    # Treat directory prefixes cleanly
    a_dir = a.rstrip("/")
    b_dir = b.rstrip("/")
    if a_dir.endswith("/**"):
        prefix = a_dir[:-3].rstrip("/")
        if b_dir == prefix or b_dir.startswith(prefix + "/"):
            return True
    if b_dir.endswith("/**"):
        prefix = b_dir[:-3].rstrip("/")
        if a_dir == prefix or a_dir.startswith(prefix + "/"):
            return True
    if a.endswith("/") and b.startswith(a):
        return True
    if b.endswith("/") and a.startswith(b):
        return True
    return False


def _verify_disjoint_globs(
    glob_sets: Sequence[tuple[str, Sequence[str]]],
) -> tuple[bool, str]:
    """Verify strictly disjoint owned_globs across named write-capable entries."""
    seen: list[tuple[str, str]] = []
    for owner, globs in glob_sets:
        for g in globs:
            norm = _normalize_glob_for_overlap(g)
            if not norm:
                continue
            for prev_owner, prev_g in seen:
                if prev_owner == owner:
                    continue
                if _globs_overlap(norm, prev_g):
                    return (
                        False,
                        f"Overlapping owned_globs between {prev_owner!r} ({prev_g!r}) and {owner!r} ({norm!r})",
                    )
            seen.append((owner, norm))
    return (True, "")


def _report_get(report: Any, key: str, default: Any = None) -> Any:
    if report is None:
        return default
    if isinstance(report, Mapping):
        return report.get(key, default)
    return getattr(report, key, default)


@dataclass(frozen=True)
class SquadMemberV1:
    """Immutable specialist member slot within a SquadBlueprintV1."""

    slot_suffix: str
    base_role: str
    overlay_id: str
    domain_focus: str
    owned_globs: tuple[str, ...] = ()
    level: str = "worker"
    instructions_delta: str = ""
    instructions_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.instructions_sha256 and self.instructions_delta:
            object.__setattr__(
                self, "instructions_sha256", _sha256_text(self.instructions_delta)
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_suffix": self.slot_suffix,
            "base_role": self.base_role,
            "overlay_id": self.overlay_id,
            "domain_focus": self.domain_focus,
            "owned_globs": list(self.owned_globs),
            "level": self.level,
            "instructions_delta": self.instructions_delta,
            "instructions_sha256": self.instructions_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SquadMemberV1:
        delta = str(data.get("instructions_delta", ""))
        return cls(
            slot_suffix=str(data.get("slot_suffix", "")),
            base_role=str(data.get("base_role", "builder")),
            overlay_id=str(data.get("overlay_id", "")),
            domain_focus=str(data.get("domain_focus", "")),
            owned_globs=_as_str_tuple(data.get("owned_globs")),
            level=str(data.get("level", "worker")),
            instructions_delta=delta,
            instructions_sha256=str(data.get("instructions_sha256", ""))
            or (_sha256_text(delta) if delta else ""),
        )


@dataclass(frozen=True)
class SquadBlueprintV1:
    """Immutable versioned blueprint for an emergent specialist squad."""

    squad_id: str
    version: str
    domain_signature: str
    task_families: tuple[str, ...]
    state: str
    topology_mode: str
    members: tuple[SquadMemberV1, ...]
    parent_squad_sha256: str = ""
    causal_synergy_score: float = 0.0
    solo_baseline_pass_rate: float = 0.0
    squad_pass_rate: float = 0.0
    evidence_count: int = 0
    firewall_receipt_sha256: str = ""
    reason: str = ""
    expiry_utc: str = ""
    blueprint_sha256: str = ""
    created_utc: str = ""
    updated_utc: str = ""
    schema_version: str = "1.0"

    def _payload_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "squad_id": self.squad_id,
            "version": self.version,
            "domain_signature": self.domain_signature,
            "task_families": list(self.task_families),
            "state": self.state,
            "topology_mode": self.topology_mode,
            "members": [m.to_dict() for m in self.members],
            "parent_squad_sha256": self.parent_squad_sha256,
            "causal_synergy_score": float(self.causal_synergy_score),
            "solo_baseline_pass_rate": float(self.solo_baseline_pass_rate),
            "squad_pass_rate": float(self.squad_pass_rate),
            "evidence_count": int(self.evidence_count),
            "firewall_receipt_sha256": self.firewall_receipt_sha256,
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "created_utc": self.created_utc,
            "updated_utc": self.updated_utc,
        }

    def __post_init__(self) -> None:
        if not self.blueprint_sha256:
            object.__setattr__(
                self,
                "blueprint_sha256",
                canonical_json_sha256(self._payload_dict()),
            )

    def to_dict(self) -> dict[str, Any]:
        payload = self._payload_dict()
        payload["blueprint_sha256"] = self.blueprint_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SquadBlueprintV1:
        raw_members = data.get("members") or ()
        members = tuple(
            m if isinstance(m, SquadMemberV1) else SquadMemberV1.from_dict(m)
            for m in raw_members
        )
        return cls(
            squad_id=str(data.get("squad_id", "")),
            version=str(data.get("version", "1.0")),
            domain_signature=str(data.get("domain_signature", "")),
            task_families=_as_str_tuple(data.get("task_families")),
            state=str(data.get("state", "SHADOW_EVAL")),
            topology_mode=str(data.get("topology_mode", "horizontal_vertical")),
            members=members,
            parent_squad_sha256=str(data.get("parent_squad_sha256", "")),
            causal_synergy_score=_as_float(data.get("causal_synergy_score"), 0.0),
            solo_baseline_pass_rate=_as_float(data.get("solo_baseline_pass_rate"), 0.0),
            squad_pass_rate=_as_float(data.get("squad_pass_rate"), 0.0),
            evidence_count=max(0, _as_int(data.get("evidence_count"), 0)),
            firewall_receipt_sha256=str(data.get("firewall_receipt_sha256", "")),
            reason=str(data.get("reason", "")),
            expiry_utc=str(data.get("expiry_utc", "")),
            blueprint_sha256=str(data.get("blueprint_sha256", "")),
            created_utc=str(data.get("created_utc", "")),
            updated_utc=str(data.get("updated_utc", "")),
            schema_version=str(data.get("schema_version", "1.0")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())

    def to_manifest_entries(
        self,
        *,
        epic_issue: str | int = "",
        ticket_issues: Sequence[str | int] = (),
        base_output_dir: str = "",
        parent_cid: str = "",
        model_by_level: Mapping[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Convert squad members into manifest conversation entries."""
        policy_tiers = load_banned_models_from_config(is_child=True)["tier_models"]
        tier_map: dict[str, str] = {
            k.lower(): str(v) for k, v in policy_tiers.items()
        }
        if model_by_level is not None:
            for k, v in model_by_level.items():
                tier_map[str(k).strip().lower()] = str(v).strip()

        tickets = [str(t) for t in ticket_issues if str(t).strip()]
        entries: list[dict[str, Any]] = []
        for idx, member in enumerate(self.members):
            lvl_key = _normalize_tier_key(member.level) or "worker"
            model_name = tier_map.get(lvl_key) or tier_map.get("worker", "gemini-helium-low")
            is_read_only = member.base_role in _READ_ONLY_ROLES or (
                member.base_role == "architect" and not member.owned_globs
            )
            axis = (
                "vertical"
                if member.base_role in ("architect", "verifier", "mutation_verifier", "coordinator", "integrator")
                or member.level in ("L2", "L3")
                else "horizontal"
            )
            entry: dict[str, Any] = {
                "slot_suffix": member.slot_suffix,
                "role": member.base_role,
                "base_role": member.base_role,
                "overlay_id": member.overlay_id,
                "squad_id": self.squad_id,
                "domain_focus": member.domain_focus,
                "owned_globs": list(member.owned_globs),
                "level": member.level,
                "model": model_name,
                "instructions_delta": member.instructions_delta,
                "instructions_sha256": member.instructions_sha256,
                "topology_mode": self.topology_mode,
                "traversal_axis": axis,
                "read_only": is_read_only,
            }
            if epic_issue != "":
                entry["epic_issue"] = str(epic_issue)
            if tickets:
                entry["ticket_issue"] = tickets[idx % len(tickets)]
                entry["ticket_issues"] = list(tickets)
            if base_output_dir:
                entry["output_dir"] = f"{base_output_dir.rstrip('/\\')}/{member.slot_suffix}"
            if parent_cid:
                entry["parent_cid"] = parent_cid
            entries.append(entry)
        return entries


def _build_member_delta(
    base_role: str,
    domain_focus: str,
    *,
    overlay_instructions: str = "",
    banned_tokens: Sequence[str] = (),
) -> str:
    if overlay_instructions and _MIN_OVERLAY_CHARS <= len(overlay_instructions) <= 800:
        return overlay_instructions
    safe_focus = _sanitize_domain_token(
        domain_focus.replace(" ", "_"), banned_tokens=banned_tokens
    )
    focus_label = (safe_focus or "scoped").replace("_", " ").replace("-", " ")
    if base_role == "architect":
        text = (
            f"Design the contract, interfaces, and disjoint ownership plan for the "
            f"{focus_label} workflow. Define explicit acceptance checks, failure "
            f"modes, and verification steps before builders edit files."
        )
    elif base_role in ("verifier", "mutation_verifier", "skeptic"):
        text = (
            f"Perform independent read-only verification for the {focus_label} workflow. "
            f"Run targeted tests and negative controls, check boundary compliance, "
            f"and report exact command outputs and remaining risks honestly."
        )
    else:
        text = (
            f"Implement the assigned {focus_label} slice inside your owned paths. "
            f"Keep changes minimal and deterministic, preserve existing public "
            f"contracts, verify via real CLI/E2E runs and lean behavioral invariants (zero mock-heavy unit tests, snapshot pins, or count change-detectors), and report exact command receipts."
        )
    if len(text) > 800:
        text = text[:799].rstrip() + "."
    return text


def evolve_and_select_squad(
    task_title: str,
    brief_text: str,
    owned_globs: Sequence[str] = (),
    repo_stack: Sequence[str] = (),
    store_dir: Path | str = DEFAULT_STORE_DIR,
    *,
    outcomes: Sequence[Any] | None = None,
    causal_synergy_report: Any = None,
    persist: bool = True,
    min_synergy_lift: float = 0.05,
    min_evidence: int = 3,
    firewall: Any = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Birth, select, refine, promote, or retire an emergent specialist squad."""
    store = SpecializationStore(store_dir)
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    policy = load_banned_models_from_config(config=config, is_child=True)
    banned_tokens = tuple(policy["banned_substrings"])
    active_outcomes = list(outcomes) if outcomes is not None else store.load_outcomes()

    domains = discover_repo_domains(
        task_title=task_title,
        brief_text=brief_text,
        owned_globs=owned_globs,
        repo_stack=repo_stack,
        outcomes=active_outcomes,
    )
    all_globs = list(dict.fromkeys(str(g).strip() for g in owned_globs if str(g).strip()))
    task_fams = tuple(dict.fromkeys(d["domain_id"] for d in domains[:4])) or ("general",)
    dom_sig = canonical_json_sha256(
        {
            "task_families": list(task_fams),
            "stack": sorted(set(str(s).strip().lower() for s in repo_stack if str(s).strip()))[:5],
        }
    )[:16]

    existing_squads = store.load_squads_jsonl()
    matching_idx: int | None = None
    for idx, sq in enumerate(existing_squads):
        if sq.state == "RETIRED":
            continue
        if sq.domain_signature == dom_sig:
            matching_idx = idx
            break
        if set(sq.task_families) & set(task_fams):
            matching_idx = idx
            break

    # Partition globs strictly disjointly across builder facets
    builder_domains = domains[:4] if domains else [
        {
            "domain_id": "core",
            "label": "Core",
            "tokens": [],
            "extensions": [],
            "globs": list(all_globs),
            "stack_signals": list(repo_stack),
            "failure_modes": [],
            "score": 0.5,
        }
    ]

    assigned_globs_set: set[str] = set()
    domain_glob_buckets: dict[str, list[str]] = {}
    for dom in builder_domains:
        bucket: list[str] = []
        for g in dom.get("globs") or ():
            gs = str(g).strip()
            norm = _normalize_glob_for_overlap(gs)
            if not gs or norm in assigned_globs_set:
                continue
            if any(_globs_overlap(norm, prev) for prev in assigned_globs_set):
                continue
            bucket.append(gs)
            assigned_globs_set.add(norm)
        domain_glob_buckets[dom["domain_id"]] = bucket

    unassigned = [
        g for g in all_globs if not any(_globs_overlap(g, prev) for prev in assigned_globs_set)
    ]
    if unassigned:
        first_id = builder_domains[0]["domain_id"]
        for g in unassigned:
            norm = _normalize_glob_for_overlap(g)
            if not any(_globs_overlap(norm, prev) for prev in assigned_globs_set):
                domain_glob_buckets.setdefault(first_id, []).append(g)
                assigned_globs_set.add(norm)

    def _validate_members_fail_closed(members: Sequence[SquadMemberV1]) -> str:
        last_sha = ""
        glob_sets: list[tuple[str, Sequence[str]]] = []
        tier_models = policy["tier_models"]
        for m in members:
            allowed, violations, fw_sha = _check_overlay_boundary_firewall(
                f"{m.slot_suffix}:{m.overlay_id or m.base_role}",
                m.instructions_delta,
                metadata={"role": m.base_role, "max_chars": 800},
                banned_models=banned_tokens,
                firewall=firewall,
            )
            if not allowed:
                raise ValueError(
                    f"Squad member {m.slot_suffix!r} rejected by boundary firewall: "
                    + "; ".join(violations)
                )
            lvl_key = _normalize_tier_key(m.level) or "worker"
            model_name = tier_models.get(lvl_key, "")
            if model_name:
                is_bad, bad_reason = is_model_or_tier_banned(
                    model_name,
                    banned_tokens,
                    is_child=True,
                    config=config,
                )
                if is_bad:
                    raise ValueError(
                        f"Squad member {m.slot_suffix!r} resolved to banned model: {bad_reason}"
                    )
            if m.owned_globs:
                glob_sets.append((m.slot_suffix, m.owned_globs))
            last_sha = fw_sha
        ok, err = _verify_disjoint_globs(glob_sets)
        if not ok:
            raise ValueError(err)
        return last_sha

    action = "selected"
    blueprint: SquadBlueprintV1

    if matching_idx is None:
        # Birth a new horizontal + vertical squad
        members_list: list[SquadMemberV1] = []
        arch_ov = resolve_auto_overlay(
            task_title=task_title,
            brief_text=brief_text,
            owned_globs=(),
            repo_stack=repo_stack,
            store_dir=store_dir,
            base_role="architect",
            auto_synthesize=False,
            persist=False,
            firewall=firewall,
        )
        arch_delta = _build_member_delta(
            "architect",
            task_fams[0],
            overlay_instructions=arch_ov.instructions,
            banned_tokens=banned_tokens,
        )
        members_list.append(
            SquadMemberV1(
                slot_suffix="architect",
                base_role="architect",
                overlay_id=arch_ov.overlay_id,
                domain_focus=task_fams[0],
                owned_globs=(),
                level="L3",
                instructions_delta=arch_delta,
            )
        )

        for idx, dom in enumerate(builder_domains, start=1):
            d_id = dom["domain_id"]
            b_globs = tuple(domain_glob_buckets.get(d_id, ()))
            # When all_globs is non-empty, avoid extra builder slots with no globs unless multiple domains
            if all_globs and not b_globs and idx > 1:
                continue
            ov_res = resolve_auto_overlay(
                task_title=f"{task_title} {dom['label']}",
                brief_text=f"{brief_text} {' '.join(dom['tokens'])}",
                owned_globs=b_globs,
                repo_stack=repo_stack,
                store_dir=store_dir,
                base_role="builder",
                auto_synthesize=True,
                persist=persist,
                firewall=firewall,
            )
            slot_name = _sanitize_domain_token(f"build_{d_id}", banned_tokens=banned_tokens) or f"build_{idx}"
            delta = _build_member_delta(
                "builder",
                d_id,
                overlay_instructions=ov_res.instructions,
                banned_tokens=banned_tokens,
            )
            members_list.append(
                SquadMemberV1(
                    slot_suffix=slot_name,
                    base_role="builder",
                    overlay_id=ov_res.overlay_id,
                    domain_focus=d_id,
                    owned_globs=b_globs,
                    level="worker",
                    instructions_delta=delta,
                )
            )

        ver_ov = resolve_auto_overlay(
            task_title=task_title,
            brief_text=brief_text,
            owned_globs=(),
            repo_stack=repo_stack,
            store_dir=store_dir,
            base_role="verifier",
            auto_synthesize=False,
            persist=False,
            firewall=firewall,
        )
        ver_delta = _build_member_delta(
            "verifier",
            task_fams[0],
            overlay_instructions=ver_ov.instructions,
            banned_tokens=banned_tokens,
        )
        members_list.append(
            SquadMemberV1(
                slot_suffix="verifier",
                base_role="verifier",
                overlay_id=ver_ov.overlay_id,
                domain_focus=task_fams[0],
                owned_globs=(),
                level="worker",
                instructions_delta=ver_delta,
            )
        )

        fw_receipt = _validate_members_fail_closed(members_list)
        topology = (
            "horizontal_vertical" if len(members_list) >= 3 else "architect_build_verify"
        )
        squad_id = (
            _sanitize_domain_token(f"squad_{task_fams[0]}_{dom_sig[:6]}", banned_tokens=banned_tokens)
            or f"squad_{dom_sig[:8]}"
        )
        blueprint = SquadBlueprintV1(
            squad_id=squad_id,
            version="1.0",
            domain_signature=dom_sig,
            task_families=task_fams,
            state="SHADOW_EVAL",
            topology_mode=topology,
            members=tuple(members_list),
            parent_squad_sha256="",
            causal_synergy_score=round(
                _as_float(
                    _report_get(causal_synergy_report, "synergy_delta")
                    if _report_get(causal_synergy_report, "synergy_delta") is not None
                    else _report_get(causal_synergy_report, "causal_synergy_score"),
                    0.0,
                ),
                6,
            ),
            solo_baseline_pass_rate=round(
                _as_float(
                    _report_get(causal_synergy_report, "best_solo_pass_rate")
                    if _report_get(causal_synergy_report, "best_solo_pass_rate") is not None
                    else _report_get(causal_synergy_report, "solo_baseline_pass_rate"),
                    0.0,
                ),
                6,
            ),
            squad_pass_rate=round(_as_float(_report_get(causal_synergy_report, "squad_pass_rate"), 0.0), 6),
            evidence_count=max(0, _as_int(_report_get(causal_synergy_report, "evidence_count"), 0)),
            firewall_receipt_sha256=fw_receipt,
            reason=str(_report_get(causal_synergy_report, "reason") or f"Birthed for domains: {', '.join(task_fams)}"),
            expiry_utc=str(_report_get(causal_synergy_report, "expiry_utc") or ""),
            created_utc=now_iso,
            updated_utc=now_iso,
        )
        existing_squads.append(blueprint)
        action = "birthed"
    else:
        cur = existing_squads[matching_idx]
        raw_syn = _report_get(causal_synergy_report, "synergy_delta")
        if raw_syn is None:
            raw_syn = _report_get(causal_synergy_report, "causal_synergy_score")
        syn_score = _as_float(raw_syn, cur.causal_synergy_score)
        raw_solo = _report_get(causal_synergy_report, "best_solo_pass_rate")
        if raw_solo is None:
            raw_solo = _report_get(causal_synergy_report, "solo_baseline_pass_rate")
        solo_rate = _as_float(raw_solo, cur.solo_baseline_pass_rate)
        sq_rate = _as_float(
            _report_get(causal_synergy_report, "squad_pass_rate"),
            cur.squad_pass_rate,
        )
        ev_count = max(
            0,
            _as_int(_report_get(causal_synergy_report, "evidence_count"), cur.evidence_count),
        )
        expiry_utc = str(_report_get(causal_synergy_report, "expiry_utc") or cur.expiry_utc)
        reason_override = str(_report_get(causal_synergy_report, "reason") or "")
        recommendation = str(_report_get(causal_synergy_report, "recommendation") or "").strip().lower()

        retire_flag = recommendation == "retire_squad" or bool(_report_get(causal_synergy_report, "retire_squad", False))
        expand_flag = recommendation == "expand_squad" or bool(_report_get(causal_synergy_report, "expand_squad", False))
        prune_flag = recommendation == "prune_member" or bool(_report_get(causal_synergy_report, "prune_member", False))
        promote_flag = recommendation == "promote_squad" or bool(_report_get(causal_synergy_report, "promote_squad", False))

        cur_focuses = {m.domain_focus for m in cur.members if m.base_role == "builder"}
        cur_globs_norm = {
            _normalize_glob_for_overlap(g) for m in cur.members for g in m.owned_globs
        }
        uncovered_domains = [
            d
            for d in domains
            if d["domain_id"] not in cur_focuses
            and any(
                not any(_globs_overlap(g, cg) for cg in cur_globs_norm)
                for g in (d.get("globs") or ())
            )
        ]

        if (
            retire_flag
            or (ev_count >= min_evidence and sq_rate < solo_rate)
            or _is_expired_utc(expiry_utc, now_dt)
        ):
            ret_reason = (
                reason_override
                or ("expired" if _is_expired_utc(expiry_utc, now_dt) else "underperformed_solo_baseline")
            )
            fw_receipt = _validate_members_fail_closed(cur.members)
            blueprint = SquadBlueprintV1(
                squad_id=cur.squad_id,
                version=cur.version,
                domain_signature=cur.domain_signature,
                task_families=cur.task_families,
                state="RETIRED",
                topology_mode=cur.topology_mode,
                members=cur.members,
                parent_squad_sha256=cur.blueprint_sha256,
                causal_synergy_score=round(syn_score, 6),
                solo_baseline_pass_rate=round(solo_rate, 6),
                squad_pass_rate=round(sq_rate, 6),
                evidence_count=ev_count,
                firewall_receipt_sha256=fw_receipt,
                reason=ret_reason,
                expiry_utc=expiry_utc,
                created_utc=cur.created_utc,
                updated_utc=now_iso,
            )
            existing_squads[matching_idx] = blueprint
            action = "retired"
            if persist:
                _locked_append_jsonl(
                    store.negative_ledger_path,
                    {
                        "kind": "squad_retired",
                        "squad_id": cur.squad_id,
                        "version": cur.version,
                        "reason": ret_reason,
                        "causal_synergy_score": round(syn_score, 6),
                        "solo_baseline_pass_rate": round(solo_rate, 6),
                        "squad_pass_rate": round(sq_rate, 6),
                        "evidence_count": ev_count,
                        "recorded_utc": now_iso,
                    },
                )
        elif expand_flag or uncovered_domains:
            new_members = list(cur.members)
            add_doms = uncovered_domains or [d for d in domains if d["domain_id"] not in cur_focuses][:1]
            existing_slots = {m.slot_suffix for m in new_members}
            used_norms = set(cur_globs_norm)
            added_any = False
            for dom in add_doms:
                d_id = dom["domain_id"]
                new_globs: list[str] = []
                for g in dom.get("globs") or ():
                    norm = _normalize_glob_for_overlap(g)
                    if norm and not any(_globs_overlap(norm, prev) for prev in used_norms):
                        new_globs.append(str(g).strip())
                        used_norms.add(norm)
                slot = _sanitize_domain_token(f"build_{d_id}", banned_tokens=banned_tokens) or f"build_{len(new_members)}"
                if slot in existing_slots:
                    slot = f"{slot}_{len(new_members)}"
                existing_slots.add(slot)
                ov_res = resolve_auto_overlay(
                    task_title=f"{task_title} {dom['label']}",
                    brief_text=f"{brief_text} {' '.join(dom['tokens'])}",
                    owned_globs=new_globs,
                    repo_stack=repo_stack,
                    store_dir=store_dir,
                    base_role="builder",
                    auto_synthesize=True,
                    persist=persist,
                    firewall=firewall,
                )
                delta = _build_member_delta(
                    "builder",
                    d_id,
                    overlay_instructions=ov_res.instructions,
                    banned_tokens=banned_tokens,
                )
                new_members.append(
                    SquadMemberV1(
                        slot_suffix=slot,
                        base_role="builder",
                        overlay_id=ov_res.overlay_id,
                        domain_focus=d_id,
                        owned_globs=tuple(new_globs),
                        level="worker",
                        instructions_delta=delta,
                    )
                )
                added_any = True
            fw_receipt = _validate_members_fail_closed(new_members)
            new_fams = tuple(dict.fromkeys(cur.task_families + tuple(d["domain_id"] for d in add_doms)))
            blueprint = SquadBlueprintV1(
                squad_id=cur.squad_id,
                version=_bump_minor_version(cur.version) if added_any else cur.version,
                domain_signature=cur.domain_signature,
                task_families=new_fams,
                state="REFINED" if added_any else cur.state,
                topology_mode="horizontal_vertical" if len(new_members) >= 3 else cur.topology_mode,
                members=tuple(new_members),
                parent_squad_sha256=cur.blueprint_sha256,
                causal_synergy_score=round(syn_score, 6),
                solo_baseline_pass_rate=round(solo_rate, 6),
                squad_pass_rate=round(sq_rate, 6),
                evidence_count=ev_count,
                firewall_receipt_sha256=fw_receipt,
                reason=reason_override or f"Expanded squad with {len(add_doms)} domain slot(s)",
                expiry_utc=expiry_utc,
                created_utc=cur.created_utc,
                updated_utc=now_iso,
            )
            existing_squads[matching_idx] = blueprint
            action = "expanded" if added_any else "selected"
        elif prune_flag and len(cur.members) > 2:
            prune_slot = str(
                _report_get(causal_synergy_report, "prune_member_slot")
                or _report_get(causal_synergy_report, "pruned_slot")
                or ""
            ).strip()
            kept = list(cur.members)
            removed = False
            if prune_slot:
                filtered = [m for m in kept if m.slot_suffix != prune_slot]
                if len(filtered) >= 2 and len(filtered) < len(kept):
                    kept = filtered
                    removed = True
            if not removed and len(kept) > 2:
                # Prune the last builder member when no explicit slot matched
                for i in range(len(kept) - 1, -1, -1):
                    if kept[i].base_role == "builder":
                        kept.pop(i)
                        removed = True
                        break
            fw_receipt = _validate_members_fail_closed(kept)
            blueprint = SquadBlueprintV1(
                squad_id=cur.squad_id,
                version=_bump_minor_version(cur.version) if removed else cur.version,
                domain_signature=cur.domain_signature,
                task_families=cur.task_families,
                state="REFINED" if removed else cur.state,
                topology_mode="horizontal_vertical" if len(kept) >= 3 else "architect_build_verify",
                members=tuple(kept),
                parent_squad_sha256=cur.blueprint_sha256,
                causal_synergy_score=round(syn_score, 6),
                solo_baseline_pass_rate=round(solo_rate, 6),
                squad_pass_rate=round(sq_rate, 6),
                evidence_count=ev_count,
                firewall_receipt_sha256=fw_receipt,
                reason=reason_override or "Pruned redundant or regressing member slot",
                expiry_utc=expiry_utc,
                created_utc=cur.created_utc,
                updated_utc=now_iso,
            )
            existing_squads[matching_idx] = blueprint
            action = "polished" if removed else "selected"
        elif promote_flag or (
            syn_score >= min_synergy_lift
            and sq_rate > solo_rate + min_synergy_lift
            and ev_count >= min_evidence
        ):
            fw_receipt = _validate_members_fail_closed(cur.members)
            blueprint = SquadBlueprintV1(
                squad_id=cur.squad_id,
                version=cur.version,
                domain_signature=cur.domain_signature,
                task_families=cur.task_families,
                state="ACTIVE",
                topology_mode=cur.topology_mode,
                members=cur.members,
                parent_squad_sha256=cur.blueprint_sha256,
                causal_synergy_score=round(syn_score, 6),
                solo_baseline_pass_rate=round(solo_rate, 6),
                squad_pass_rate=round(sq_rate, 6),
                evidence_count=ev_count,
                firewall_receipt_sha256=fw_receipt,
                reason=reason_override or f"Promoted with synergy={syn_score:.4f}",
                expiry_utc=expiry_utc,
                created_utc=cur.created_utc,
                updated_utc=now_iso,
            )
            existing_squads[matching_idx] = blueprint
            action = "promoted"
        else:
            fw_receipt = _validate_members_fail_closed(cur.members)
            blueprint = SquadBlueprintV1(
                squad_id=cur.squad_id,
                version=cur.version,
                domain_signature=cur.domain_signature,
                task_families=cur.task_families,
                state=cur.state,
                topology_mode=cur.topology_mode,
                members=cur.members,
                parent_squad_sha256=cur.parent_squad_sha256,
                causal_synergy_score=round(syn_score, 6),
                solo_baseline_pass_rate=round(solo_rate, 6),
                squad_pass_rate=round(sq_rate, 6),
                evidence_count=ev_count,
                firewall_receipt_sha256=fw_receipt,
                reason=reason_override or cur.reason,
                expiry_utc=expiry_utc,
                created_utc=cur.created_utc,
                updated_utc=now_iso,
            )
            existing_squads[matching_idx] = blueprint
            action = "selected"

    if persist:
        store.save_squads_jsonl(existing_squads)

    return {
        "squad": blueprint,
        "squad_dict": blueprint.to_dict(),
        "action": action,
        "discovered_domains": domains,
        "squads_jsonl_path": str(store.squads_path),
        "overlays_jsonl_path": str(store.overlays_path),
        "disjoint_globs_verified": True,
        "firewall_verified": True,
        "persisted": bool(persist),
    }


def inject_squad_into_manifest(
    manifest: Mapping[str, Any],
    squad_blueprint: SquadBlueprintV1 | Mapping[str, Any],
    *,
    epic_issue: str | int = "",
    ticket_issues: Sequence[str | int] = (),
    base_output_dir: str = "",
    parent_cid: str = "",
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a new manifest with squad entries appended, enforcing disjoint globs and banned models."""
    bp = (
        squad_blueprint
        if isinstance(squad_blueprint, SquadBlueprintV1)
        else SquadBlueprintV1.from_dict(squad_blueprint)
    )
    policy = load_banned_models_from_config(config=config, is_child=True)
    tier_models: dict[str, str] = {
        k.lower(): str(v) for k, v in policy["tier_models"].items()
    }

    existing_convs_raw = manifest.get("conversations") or ()
    existing_convs: list[dict[str, Any]] = [
        dict(c) for c in existing_convs_raw if isinstance(c, Mapping)
    ]

    new_entries = bp.to_manifest_entries(
        epic_issue=epic_issue,
        ticket_issues=ticket_issues,
        base_output_dir=base_output_dir,
        parent_cid=parent_cid,
        model_by_level=tier_models,
    )

    combined_convs = existing_convs + new_entries

    # Enforce banned-model policy fail-closed on every squad entry
    for entry in new_entries:
        model_name = str(entry.get("model") or "").strip()
        if model_name:
            is_bad, bad_reason = is_model_or_tier_banned(
                model_name,
                policy["banned_substrings"],
                is_child=True,
                config=config,
            )
            if is_bad:
                raise ValueError(
                    f"Manifest entry {entry.get('slot_suffix')!r} uses banned model: {bad_reason}"
                )

    # Enforce strictly disjoint owned_globs across all write-capable entries
    glob_sets: list[tuple[str, Sequence[str]]] = []
    for idx, entry in enumerate(combined_convs):
        if bool(entry.get("read_only", False)):
            continue
        globs = _as_str_tuple(entry.get("owned_globs"))
        if globs:
            owner = str(entry.get("slot_suffix") or entry.get("role") or f"entry_{idx}")
            glob_sets.append((owner, globs))
    ok, err = _verify_disjoint_globs(glob_sets)
    if not ok:
        raise ValueError(err)

    result = dict(manifest)
    result["conversations"] = combined_convs
    return result


__all__ = [
    "AutoOverlayResolutionV1",
    "BUILTIN_SPECIALIST_ARCHETYPES",
    "BanditArmStateV1",
    "CORE_WORKFLOW_ROLES",
    "ColdStartPrior",
    "ContextualSpecializationBandit",
    "DEFAULT_ABSTAIN_THRESHOLD",
    "DEFAULT_BASELINE_COST_USD",
    "DEFAULT_STORE_DIR",
    "JEV_HOSTED_MODEL_ID",
    "JEV_HOSTED_PROFILE",
    "JEV_INPUT_USD_PER_1M_TOKENS",
    "JEV_INPUT_USD_PER_TOKEN",
    "JEV_OUTPUT_USD_PER_1M_TOKENS",
    "JEV_OUTPUT_USD_PER_TOKEN",
    "JEV_PRICING_PROFILE_NAME",
    "JEV_TEXT_LATENCY_P50_MS",
    "JEV_VISION_LATENCY_P50_MS",
    "JEV_VISION_LATENCY_P95_MS",
    "MAX_RATIONALE_CHARS",
    "VALID_COST_PROVENANCES",
    "VALID_SQUAD_STATES",
    "VALID_SQUAD_TOPOLOGIES",
    "LeakageError",
    "RankedSpecializationComboV1",
    "RoleOutcomeEventV1",
    "RoleScorecardV1",
    "SelectionCandidateV1",
    "SelectionReceiptV1",
    "SpecialistArchetypeV1",
    "SpecializationStore",
    "SquadBlueprintV1",
    "SquadMemberV1",
    "compose_archetype_overlay",
    "compute_brier_score",
    "compute_dylan_importance",
    "compute_ece_10bin",
    "default_cold_start_priors",
    "discover_repo_domains",
    "estimate_jev_hosted_cost_usd",
    "evolve_and_select_squad",
    "get_builtin_archetype",
    "inject_squad_into_manifest",
    "is_model_or_tier_banned",
    "list_builtin_archetypes",
    "load_banned_models_from_config",
    "rank_role_overlay_tier_combos",
    "resolve_auto_overlay",
    "select_specialist",
    "wilson_ci_95",
]
