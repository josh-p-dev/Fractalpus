"""Live hosted-``jev-1.16.0`` Automatic Transmission routing engine for Fractalpus.

Classifies task complexity and risk using hosted TypeSafe ``jev-1.16.0`` (System 1)
with deterministic fail-open fallback, clamps selected gears and models against
the org's safety rails (``banned_models``, ``allowed_*_models``, ``[min_gear, max_gear]``),
and optionally emits structured JSONL audit receipts to ``.ops/routing_ledger.jsonl``.

Pure Python 3.10+ stdlib. Zero ``sys.path`` mutations and zero bare ``from scripts`` imports.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import fnmatch
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Mapping, Sequence

from ._paths import load_plugin_script
from . import jev_adapter
from .jev_receipt_lock import ensure_locked_receipt_writer as _ensure_locked_receipt_writer
from .budget.ledger import HOSTED_JEV_MODEL_ID
from .routing.thompson_bandit import (
    ContextualThompsonBandit,
    infer_repo_stack,
    normalize_complexity_bucket,
)

try:
    from .storage_io import locked_append_jsonl as _locked_append_jsonl
except Exception:  # pragma: no cover - defensive fallback
    _locked_append_jsonl = None

try:
    from . import gear_shifting as _gear_shifting
except ImportError:  # pragma: no cover - wheel/script fallback
    _gear_shifting = load_plugin_script("gear_shifting")

_config_loader = load_plugin_script("config_loader")

GEAR_ORDER: tuple[str, ...] = ("eco", "cruise", "high", "overdrive")
VALID_LEVELS: tuple[str, ...] = ("l0", "l1", "l2", "l3", "worker", "peer_sniper")
DEFAULT_JEV_MODEL: str = HOSTED_JEV_MODEL_ID
DEFAULT_TIMEOUT_S: float = 1.4
LEDGER_SCHEMA: str = "transmission_decision_v1"
OUTCOME_LEDGER_SCHEMA: str = "routing_outcome_v1"

_SENSITIVE_GLOB_PATTERNS: tuple[str, ...] = (
    "hooks/**",
    "hooks/*",
    "crates/**",
    "crates/*",
    ".github/workflows/**",
    ".github/workflows/*",
    "*security*",
    "*immutable_rails*",
    "*secret*",
    "*auth*",
    "*win32*",
    "*hdesk*",
)

_MECHANICAL_GLOB_PATTERNS: tuple[str, ...] = (
    "docs/**",
    "docs/*",
    "*.md",
    "**/*.md",
    "README*",
    "**/README*",
    "LICENSE*",
    "**/LICENSE*",
    "CHANGELOG*",
    "**/CHANGELOG*",
)

_COMPLEXITY_KEYWORDS: tuple[str, ...] = (
    "architecture",
    "concurrency",
    "race",
    "rust",
    "win32",
    "hdesk",
    "migration",
    "security",
    "isolation",
    "cryptographic",
    "novel",
)

_MECHANICAL_KEYWORDS: tuple[str, ...] = (
    "typo",
    "docs",
    "readme",
    "hygiene",
    "bump",
    "formatting",
    "rename",
    "comment",
)

_CRITICAL_KEYWORDS: frozenset[str] = frozenset(
    {"security", "isolation", "cryptographic", "win32", "hdesk", "rust"}
)

_WORD_SPLIT_RE = re.compile(r"[a-z0-9_-]+")
_INJECTED_BOILERPLATE_SECTION_RE = re.compile(
    r"(?ms)^##\s+(?:Pre-Flight Organism Context|Pre-Dispatch Binding)\b.*?(?=^##\s+|\Z)"
)
_INJECTED_METADATA_LINE_RE = re.compile(
    r"(?mi)^\s*(?:\[(?:Squad|Role Overlay|Cone Memory|scar:)[^\]]*\].*|###\s+(?:SmartScripts|Active Scars|Prior Art|Specialist Overlay|Stigmergic Pre-Dispatch Route|Squad Chemistry Overlay)\b.*|-\s*(?:rust-check|rust-test|stack-rust-cargo-verify)\b.*)$"
)

_GEAR_CRITERIA: dict[str, str] = {
    "eco": (
        "Low-risk mechanical or documentation work: docs, markdown, typos, "
        "formatting, renames, comments, version bumps; no sensitive paths and retry_count=0."
    ),
    "cruise": (
        "Standard engineering work: typical multi-file features, normal scripts, "
        "bug fixes, or tests without sensitive security/runtime paths."
    ),
    "high": (
        "Elevated risk or complexity: sensitive paths (hooks/**, crates/**, "
        ".github/workflows/**, auth/security), architecture/concurrency/novelty keywords, "
        "or retry_count >= 1."
    ),
    "overdrive": (
        "Critical high-risk work: security/immutable_rails/Rust Win32 isolation with "
        "multiple risk signals, or repeated failures (retry_count >= 2)."
    ),
}


@dataclass(frozen=True)
class TransmissionDecision:
    """Structured routing decision emitted by Automatic Transmission."""

    gear: str
    selected_model: str
    level: str
    role: str
    tier_range: list[str]
    source: str
    confidence: float | None
    jev_call_id: str | None
    latency_ms: int
    rationale: str
    dropped_banned: list[str]
    clamped: bool
    signals: dict[str, Any]
    timestamp_utc: str
    context_key: str | None = None
    posterior_mean: float | None = None
    sampled_utility: float | None = None
    selected_gear: str = ""
    bandit_source: str | None = None
    routing_engine: str | None = None
    epistemic_uncertainty: float | None = None
    speculative_fork_k: int = 1
    routing_ledger_samples: int = 0

    def __post_init__(self) -> None:
        if not self.selected_gear:
            object.__setattr__(self, "selected_gear", self.gear)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clamp_unit_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    if not math.isfinite(fval):
        return None
    return max(0.0, min(1.0, fval))


def _compute_speculative_fork_k(epistemic_uncertainty: float | None) -> int:
    """Compute algorithmic search-tree branching factor ``k`` in ``{1, 2, 3}``."""
    u = _clamp_unit_float(epistemic_uncertainty)
    if u is None or u < 0.35:
        return 1
    if u < 0.65:
        return 2
    return 3


def _extract_assessed_uncertainty(result: Any) -> float | None:
    """Extract and clamp epistemic uncertainty from any Contract B result shape."""
    if result is None or isinstance(result, bool):
        return None
    if isinstance(result, (int, float)):
        return _clamp_unit_float(result)
    if isinstance(result, Mapping):
        raw = result.get("epistemic_uncertainty")
        if raw is None:
            raw = result.get("uncertainty")
        return _clamp_unit_float(raw)
    raw = getattr(result, "epistemic_uncertainty", None)
    if raw is None:
        raw = getattr(result, "uncertainty", None)
    clamped = _clamp_unit_float(raw)
    if clamped is not None:
        return clamped
    to_dict_fn = getattr(result, "to_dict", None)
    if callable(to_dict_fn):
        as_dict = to_dict_fn()
        if isinstance(as_dict, Mapping):
            raw_d = as_dict.get("epistemic_uncertainty")
            if raw_d is None:
                raw_d = as_dict.get("uncertainty")
            return _clamp_unit_float(raw_d)
    return None


def _derive_epistemic_uncertainty(
    epistemic_uncertainty: float | None,
    calibration_outcomes_path: str | Path | None,
    eff_ops_dir: Path,
) -> float | None:
    """Return clamped epistemic uncertainty from explicit input or brier tracker."""
    explicit = _clamp_unit_float(epistemic_uncertainty)
    if explicit is not None:
        return explicit

    outcomes_file = (
        Path(calibration_outcomes_path)
        if calibration_outcomes_path is not None
        else (eff_ops_dir / "calibration_outcomes.jsonl")
    )
    if not outcomes_file.is_file():
        return None

    try:
        from fractalpus.calibration import brier_tracker

        load_fn = getattr(brier_tracker, "load_outcomes", None)
        if not callable(load_fn):
            return None
        outcomes_raw = load_fn(outcomes_file)
        if (
            isinstance(outcomes_raw, tuple)
            and len(outcomes_raw) == 2
            and isinstance(outcomes_raw[0], (list, tuple))
        ):
            outcomes = outcomes_raw[0]
        else:
            outcomes = outcomes_raw
        if not outcomes:
            return None

        assess_fn = getattr(brier_tracker, "assess_epistemic_uncertainty", None)
        if callable(assess_fn):
            assessed = assess_fn(outcomes=outcomes)
            clamped = _extract_assessed_uncertainty(assessed)
            if clamped is not None:
                return clamped

        compute_fn = getattr(brier_tracker, "compute_colmad_weights", None)
        if callable(compute_fn):
            weights_summary = compute_fn(outcomes)
            reports = weights_summary.get("reports", {}) if isinstance(weights_summary, Mapping) else {}
            briers = [
                float(rep["brier_score"])
                for rep in reports.values()
                if isinstance(rep, Mapping)
                and not isinstance(rep.get("brier_score"), bool)
                and isinstance(rep.get("brier_score"), (int, float))
                and math.isfinite(float(rep["brier_score"]))
            ]
            if briers:
                return _clamp_unit_float(sum(briers) / len(briers))
        return None
    except Exception:
        return None


def _normalize_level(level: str | None) -> str:
    norm = str(level or "worker").strip().lower()
    if norm in ("subagent", "l3_subagent"):
        return "worker"
    if norm in VALID_LEVELS:
        return norm
    return "worker"


def _normalize_globs(owned_globs: Sequence[str] | str | None) -> list[str]:
    if owned_globs is None:
        return []
    if isinstance(owned_globs, str):
        items = [g.strip() for g in owned_globs.split(",")]
    else:
        items = [str(g).strip() for g in owned_globs]
    return [g.replace("\\", "/") for g in items if g]


def _matches_any_pattern(path_str: str, patterns: tuple[str, ...]) -> bool:
    norm = path_str.replace("\\", "/").lstrip("./")
    low = norm.lower()
    for pat in patterns:
        pat_low = pat.lower()
        if fnmatch.fnmatch(low, pat_low):
            return True
        # Handle substring-style globs anywhere in nested paths
        if pat_low.startswith("*") and pat_low.endswith("*") and len(pat_low) > 2:
            if pat_low[1:-1] in low:
                return True
    return False


def _strip_injected_metadata(text: str) -> str:
    cleaned = _INJECTED_BOILERPLATE_SECTION_RE.sub(" ", str(text or ""))
    cleaned = _INJECTED_METADATA_LINE_RE.sub(" ", cleaned)
    return cleaned


def _extract_tokens(text: str) -> set[str]:
    return set(_WORD_SPLIT_RE.findall(_strip_injected_metadata(text).lower()))


def extract_task_signals(
    *,
    level: str,
    role: str,
    title: str = "",
    brief_text: str = "",
    owned_globs: Sequence[str] | str | None = None,
    retry_count: int = 0,
) -> dict[str, Any]:
    """Extract exact deterministic routing signals from task metadata."""
    norm_level = _normalize_level(level)
    norm_role = str(role or "").strip().lower() or "worker"
    globs = _normalize_globs(owned_globs)
    retries = max(0, int(retry_count or 0))

    sensitive_globs = [g for g in globs if _matches_any_pattern(g, _SENSITIVE_GLOB_PATTERNS)]
    mechanical_globs = [g for g in globs if _matches_any_pattern(g, _MECHANICAL_GLOB_PATTERNS)]

    combined_text = f"{title or ''}\n{brief_text or ''}"
    tokens = _extract_tokens(combined_text)
    complexity_keywords = [kw for kw in _COMPLEXITY_KEYWORDS if kw in tokens]
    mechanical_keywords = [kw for kw in _MECHANICAL_KEYWORDS if kw in tokens]

    return {
        "level": norm_level,
        "role": norm_role,
        "file_count": len(globs),
        "glob_count": len(globs),
        "sensitive_globs": sensitive_globs,
        "mechanical_globs": mechanical_globs,
        "complexity_keywords": complexity_keywords,
        "mechanical_keywords": mechanical_keywords,
        "retry_count": retries,
    }


def deterministic_gear_score(
    *,
    level: str,
    role: str,
    title: str = "",
    brief_text: str = "",
    owned_globs: Sequence[str] | str | None = None,
    retry_count: int = 0,
    signals: Mapping[str, Any] | None = None,
) -> tuple[str, str, dict[str, Any]]:
    """Deterministically score a task into ``eco | cruise | high | overdrive``."""
    sig = (
        dict(signals)
        if signals is not None
        else extract_task_signals(
            level=level,
            role=role,
            title=title,
            brief_text=brief_text,
            owned_globs=owned_globs,
            retry_count=retry_count,
        )
    )

    sens = list(sig.get("sensitive_globs") or [])
    mech_globs = list(sig.get("mechanical_globs") or [])
    comp_kws = list(sig.get("complexity_keywords") or [])
    mech_kws = list(sig.get("mechanical_keywords") or [])
    retries = int(sig.get("retry_count") or 0)
    glob_count = int(sig.get("glob_count") or 0)
    low_text = f"{title or ''} {brief_text or ''}".lower()

    has_immutable_rails = "immutable_rails" in low_text or any(
        "immutable_rails" in g.lower() for g in sens
    )
    critical_kw_hits = [kw for kw in comp_kws if kw in _CRITICAL_KEYWORDS]

    # Overdrive: repeated failures or multi-signal critical security/isolation risk
    if retries >= 2:
        return (
            "overdrive",
            f"deterministic: retry_count={retries} >= 2 requires overdrive",
            sig,
        )
    if (has_immutable_rails and (sens or comp_kws)) or (
        len(sens) >= 1 and len(critical_kw_hits) >= 2
    ):
        reasons = []
        if has_immutable_rails:
            reasons.append("immutable_rails")
        if sens:
            reasons.append(f"sensitive_globs={len(sens)}")
        if critical_kw_hits:
            reasons.append(f"critical_kws={','.join(critical_kw_hits)}")
        return (
            "overdrive",
            f"deterministic: critical multi-signal risk ({'; '.join(reasons)})",
            sig,
        )

    # High: sensitive paths, complexity keywords, or retry escalation
    if sens or comp_kws or retries >= 1:
        reasons = []
        if sens:
            reasons.append(f"sensitive_globs={len(sens)}")
        if comp_kws:
            reasons.append(f"complexity_kws={','.join(comp_kws[:4])}")
        if retries >= 1:
            reasons.append(f"retry_count={retries}")
        return (
            "high",
            f"deterministic: elevated risk ({'; '.join(reasons)})",
            sig,
        )

    # Eco: strictly low-risk docs/mechanical chores with zero retries & no complexity
    all_globs_mechanical = glob_count > 0 and len(mech_globs) == glob_count
    if all_globs_mechanical or (glob_count == 0 and mech_kws):
        if all_globs_mechanical:
            reason = f"all {glob_count} glob(s) mechanical"
        else:
            reason = f"mechanical keywords ({','.join(mech_kws[:4])})"
        return (
            "eco",
            f"deterministic: low-risk chore ({reason})",
            sig,
        )

    # Cruise: standard multi-file features, normal scripts/tests
    return (
        "cruise",
        f"deterministic: standard task (globs={glob_count}, retries={retries})",
        sig,
    )


def _is_model_allowed(
    model: str,
    *,
    level: str,
    cfg: dict[str, Any],
) -> tuple[bool, str | None]:
    """Return ``(allowed, reason_if_disallowed)`` using config safety rails."""
    cand = str(model or "").strip()
    if not cand:
        return False, "empty"
    allow_l0 = level == "l0"
    banned, sub = _config_loader.is_model_banned(cand, allow_l0=allow_l0, cfg=cfg)
    if banned:
        return False, f"banned:{sub}"

    models_cfg = cfg.get("models") or {}
    if level == "peer_sniper":
        raw_allow = models_cfg.get("allowed_peer_sniper_models") or []
        if raw_allow:
            allowed_set = _config_loader.resolve_allowed_peer_sniper_models(cfg=cfg)
            canonical = _config_loader.resolve_model_alias(cand, cfg)
            if canonical not in allowed_set and cand not in allowed_set:
                return False, "not_in_allowed_peer_sniper_models"
        return True, None

    allow_key = "allowed_l0_models" if allow_l0 else "allowed_child_models"
    raw_allow = models_cfg.get(allow_key) or []
    if raw_allow:
        allowed_set = _config_loader.resolve_allowed_models(allow_l0=allow_l0, cfg=cfg)
        canonical = _config_loader.resolve_model_alias(cand, cfg)
        if canonical not in allowed_set and cand not in allowed_set:
            return False, f"not_in_{allow_key}"
    return True, None


def _build_safe_tier_range(
    *,
    level: str,
    cfg: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """Build deduplicated safe ordered ``[eco -> overdrive]`` model list for a tier."""
    catalog = _gear_shifting.get_gears_catalog(cfg)
    tier_range: list[str] = []
    dropped_banned: list[str] = []
    seen_models: set[str] = set()
    seen_dropped: set[str] = set()

    for gear_name in GEAR_ORDER:
        gdef = catalog.get(gear_name) or {}
        raw_models = (gdef.get("models") or {}).get(level) or []
        if isinstance(raw_models, str):
            raw_models = [raw_models]
        for m in raw_models:
            cand = str(m or "").strip()
            if not cand:
                continue
            allowed, _reason = _is_model_allowed(cand, level=level, cfg=cfg)
            if allowed:
                if cand not in seen_models:
                    seen_models.add(cand)
                    tier_range.append(cand)
            else:
                if cand not in seen_dropped:
                    seen_dropped.add(cand)
                    dropped_banned.append(cand)

    # Fallback to configured tier default if catalog had no safe models
    if not tier_range:
        models_cfg = cfg.get("models") or {}
        fallback = str(models_cfg.get(level) or models_cfg.get("worker") or "").strip()
        if fallback:
            allowed, _reason = _is_model_allowed(fallback, level=level, cfg=cfg)
            if allowed:
                tier_range.append(fallback)
            elif fallback not in seen_dropped:
                seen_dropped.add(fallback)
                dropped_banned.append(fallback)

    return tier_range, dropped_banned


def _extract_gear_choice(answer: Mapping[str, Any] | None) -> tuple[str | None, float | None, str]:
    """Parse ``decision.answer`` across supported choice payload shapes."""
    if not isinstance(answer, Mapping):
        return None, None, ""
    payload: Mapping[str, Any] = answer
    if isinstance(answer.get("answers"), Mapping):
        payload = answer["answers"]
    raw = payload.get("gear")
    if raw is None and len(payload) == 1:
        raw = next(iter(payload.values()))

    choice: str | None = None
    confidence: float | None = None
    rationale = ""

    if isinstance(raw, str):
        choice = raw.strip().lower()
    elif isinstance(raw, Mapping):
        for key in ("choice", "value", "selected", "answer", "gear"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                choice = val.strip().lower()
                break
        if choice is None and isinstance(raw.get("probabilities"), Mapping):
            probs = raw["probabilities"]
            best_k = None
            best_p = -1.0
            for k, v in probs.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v > best_p:
                    best_k = str(k).strip().lower()
                    best_p = float(v)
            if best_k in GEAR_ORDER:
                choice = best_k
                confidence = best_p
        if confidence is None:
            raw_conf = raw.get("confidence")
            if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
                confidence = float(raw_conf)
        raw_rat = raw.get("rationale") or raw.get("reason")
        if isinstance(raw_rat, str):
            rationale = raw_rat.strip()

    if choice not in GEAR_ORDER:
        return None, None, ""
    return choice, confidence, rationale


def classify_task_gear(
    *,
    level: str,
    role: str,
    title: str = "",
    brief_text: str = "",
    owned_globs: Sequence[str] | str | None = None,
    retry_count: int = 0,
    signals: Mapping[str, Any] | None = None,
    tier_range: Sequence[str] | None = None,
    cfg: dict[str, Any] | None = None,
    cwd: str | Path | None = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    opener: Any = None,
) -> dict[str, Any]:
    """Call hosted ``jev-1.16.0`` to classify a task into a transmission gear.

    Fails open cleanly on disabled config, missing API key, network error,
    timeout, or invalid response. Never fabricates a ``jev_call_id``.
    """
    loaded_cfg = cfg if cfg is not None else _config_loader.load_config(cwd)
    jev_cfg = loaded_cfg.get("jev") if isinstance(loaded_cfg.get("jev"), Mapping) else {}
    if not bool(jev_cfg.get("enabled", True)):
        return {"ok": False, "reason": "jev_disabled"}
    live_hooks = (
        jev_cfg.get("live_hooks") if isinstance(jev_cfg.get("live_hooks"), Mapping) else {}
    )
    if not bool(live_hooks.get("route_model", True)):
        return {"ok": False, "reason": "route_model_hook_disabled"}

    if opener is None and not jev_adapter.is_configured():
        return {"ok": False, "reason": "jev_unconfigured"}

    sig = (
        dict(signals)
        if signals is not None
        else extract_task_signals(
            level=level,
            role=role,
            title=title,
            brief_text=brief_text,
            owned_globs=owned_globs,
            retry_count=retry_count,
        )
    )
    state = {
        "task": "auto_transmission_gear_routing",
        "level": _normalize_level(level),
        "role": str(role or "").strip().lower() or "worker",
        "title": str(title or "")[:300],
        "brief_excerpt": str(brief_text or "")[:1200],
        "owned_globs": _normalize_globs(owned_globs)[:40],
        "retry_count": max(0, int(retry_count or 0)),
        "signals": sig,
        "tier_range": list(tier_range or []),
    }
    questions = [
        {
            "id": "gear",
            "type": "choice",
            "criteria": dict(_GEAR_CRITERIA),
            "instructions": (
                "Select the optimal Automatic Transmission gear (eco, cruise, high, overdrive) "
                "for this task based on risk, sensitive paths, complexity keywords, and retries."
            ),
        }
    ]

    eff_timeout = min(max(0.2, float(timeout_s)), 1.5)
    ops_dir = Path(cwd) / ".ops" if cwd is not None else None
    emit_receipt = bool(ops_dir is not None and ops_dir.is_dir())
    receipt_ledger_path = (ops_dir / "jev_receipts.jsonl") if emit_receipt and ops_dir else None

    t0 = time.monotonic()
    try:
        if emit_receipt:
            _ensure_locked_receipt_writer(getattr(jev_adapter, "_receipts_mod", None))
            _ensure_locked_receipt_writer(jev_adapter)
        decision = jev_adapter.ask_pack(
            state,
            questions,
            model=DEFAULT_JEV_MODEL,
            timeout_s=eff_timeout,
            max_retries=0,
            caller_scope="fractalpus.auto_transmission",
            opener=opener,
            receipt_ledger_path=receipt_ledger_path,
            emit_receipt=emit_receipt,
        )
    except Exception as exc:
        return {
            "ok": False,
            "reason": f"jev_exception:{type(exc).__name__}",
            "latency_ms": int((time.monotonic() - t0) * 1000),
        }

    latency_ms = int(getattr(decision, "latency_ms", 0) or int((time.monotonic() - t0) * 1000))
    if getattr(decision, "status", None) != "ok":
        return {
            "ok": False,
            "reason": str(
                getattr(decision, "fallback_reason", None)
                or getattr(decision, "error_code", None)
                or f"jev_status_{getattr(decision, 'status', 'unknown')}"
            ),
            "latency_ms": latency_ms,
        }

    gear, confidence, rationale = _extract_gear_choice(getattr(decision, "answer", None))
    if gear is None:
        return {
            "ok": False,
            "reason": "jev_invalid_gear_choice",
            "latency_ms": latency_ms,
        }

    call_id = getattr(decision, "call_id", None)
    return {
        "ok": True,
        "gear": gear,
        "confidence": confidence,
        "rationale": rationale or f"jev-1.16.0 selected gear={gear}",
        "jev_call_id": str(call_id) if call_id else None,
        "latency_ms": latency_ms,
    }


def _append_routing_ledger(
    record: Mapping[str, Any],
    *,
    ledger_path: str | Path | None,
    cwd: str | Path | None,
    emit_ledger: bool,
) -> None:
    if not emit_ledger:
        return
    if ledger_path is not None:
        target = Path(ledger_path)
        target.parent.mkdir(parents=True, exist_ok=True)
    elif cwd is not None:
        ops_dir = Path(cwd) / ".ops"
        if not ops_dir.is_dir():
            return
        target = ops_dir / "routing_ledger.jsonl"
    else:
        return

    try:
        if _locked_append_jsonl is not None:
            _locked_append_jsonl(target, record)
        else:
            line = json.dumps(dict(record), ensure_ascii=False, separators=(",", ":")) + "\n"
            with target.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass


def record_routing_outcome(
    ledger_path: str | Path,
    *,
    gear: str,
    level: str,
    role: str,
    passed: bool,
    selected_model: str = "",
    actual_usd: float | None = None,
    latency_ms: float | None = None,
    epistemic_uncertainty: float | None = None,
    slot: str | None = None,
    epic: str | int | None = None,
    complexity_bucket: str | None = None,
    repo_stack: str | None = None,
) -> dict[str, Any]:
    """Append a normalized ``routing_outcome_v1`` receipt to ``ledger_path``."""
    norm_gear = str(gear or "").strip().lower()
    if norm_gear not in GEAR_ORDER:
        raise ValueError(f"gear must be one of {GEAR_ORDER}, got {gear!r}")

    norm_level = _normalize_level(level)
    norm_role = str(role or "").strip().lower() or "worker"
    norm_passed = bool(passed)
    norm_uncertainty = _clamp_unit_float(epistemic_uncertainty)

    def _finite_float_or_none(value: float | None) -> float | None:
        if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        fval = float(value)
        return fval if math.isfinite(fval) else None

    norm_complexity = (
        str(complexity_bucket).strip().lower()
        if complexity_bucket is not None and str(complexity_bucket).strip()
        else None
    )
    norm_repo_stack = (
        str(repo_stack).strip().lower()
        if repo_stack is not None and str(repo_stack).strip()
        else None
    )

    record: dict[str, Any] = {
        "schema": OUTCOME_LEDGER_SCHEMA,
        "timestamp_utc": _utc_now_iso(),
        "gear": norm_gear,
        "selected_gear": norm_gear,
        "level": norm_level,
        "role": norm_role,
        "selected_model": str(selected_model or "").strip(),
        "passed": norm_passed,
        "first_pass_ci": norm_passed,
        "verified_pass": norm_passed,
        "outcome": "pass" if norm_passed else "fail",
        "actual_usd": _finite_float_or_none(actual_usd),
        "latency_ms": _finite_float_or_none(latency_ms),
        "epistemic_uncertainty": norm_uncertainty,
        "slot": slot,
        "epic": epic,
        "complexity_bucket": norm_complexity,
        "repo_stack": norm_repo_stack,
    }
    _append_routing_ledger(
        record,
        ledger_path=ledger_path,
        cwd=None,
        emit_ledger=True,
    )
    return record


def _select_model_for_gear(
    gear: str,
    *,
    level: str,
    tier_range: list[str],
    cfg: dict[str, Any],
    dropped_banned: list[str],
) -> tuple[str, bool]:
    """Map ``gear`` to a safe model for ``level``, clamping to ``tier_range``."""
    catalog = _gear_shifting.get_gears_catalog(cfg)
    gdef = catalog.get(gear) or {}
    raw_candidates = (gdef.get("models") or {}).get(level) or []
    if isinstance(raw_candidates, str):
        raw_candidates = [raw_candidates]

    clamped = False
    for m in raw_candidates:
        cand = str(m or "").strip()
        if not cand:
            continue
        allowed, _reason = _is_model_allowed(cand, level=level, cfg=cfg)
        if allowed:
            return cand, clamped
        if cand not in dropped_banned:
            dropped_banned.append(cand)
        clamped = True

    if tier_range:
        # Clamp to closest available slot in safe tier_range
        idx_map = {"eco": 0, "cruise": 1, "high": 2, "overdrive": 3}
        g_idx = idx_map.get(gear, 1)
        pos = min(len(tier_range) - 1, int(round(g_idx * (len(tier_range) - 1) / 3.0)))
        return tier_range[pos], True

    # Absolute last-resort safe default from config (fail-closed against banned models)
    models_cfg = cfg.get("models") or {}
    fallback = str(models_cfg.get(level) or models_cfg.get("worker") or "").strip()
    if fallback:
        allowed, _reason = _is_model_allowed(fallback, level=level, cfg=cfg)
        if allowed:
            return fallback, True
        if fallback not in dropped_banned:
            dropped_banned.append(fallback)
    return "", True


def _resolve_gear_envelope(cfg: dict[str, Any]) -> tuple[str, str]:
    gs = cfg.get("gear_state") if isinstance(cfg.get("gear_state"), Mapping) else {}
    min_g = str(gs.get("min_gear") or "eco").strip().lower()
    max_g = str(gs.get("max_gear") or "overdrive").strip().lower()
    if min_g not in GEAR_ORDER:
        min_g = "eco"
    if max_g not in GEAR_ORDER:
        max_g = "overdrive"
    if GEAR_ORDER.index(min_g) > GEAR_ORDER.index(max_g):
        return "eco", "overdrive"
    return min_g, max_g


def _clamp_gear_local(gear: str, min_gear: str, max_gear: str, cfg: dict[str, Any]) -> tuple[str, bool]:
    try:
        clamped = _gear_shifting.clamp_gear(gear, min_gear, max_gear, cfg=cfg)
        return clamped, clamped != gear
    except Exception:
        lo_idx = GEAR_ORDER.index(min_gear) if min_gear in GEAR_ORDER else 0
        hi_idx = GEAR_ORDER.index(max_gear) if max_gear in GEAR_ORDER else len(GEAR_ORDER) - 1
        g_idx = GEAR_ORDER.index(gear) if gear in GEAR_ORDER else 1
        if g_idx < lo_idx:
            return GEAR_ORDER[lo_idx], True
        if g_idx > hi_idx:
            return GEAR_ORDER[hi_idx], True
        return gear, False


def select_transmission_gear_and_model(
    *,
    level: str,
    role: str = "worker",
    title: str = "",
    brief_text: str = "",
    owned_globs: Sequence[str] | str | None = None,
    retry_count: int = 0,
    cfg: dict[str, Any] | None = None,
    cwd: str | Path | None = None,
    use_jev: bool = True,
    explicit_model: str = "",
    requested_gear: str | None = None,
    slot: str | None = None,
    epic: str | int | None = None,
    ledger_path: str | Path | None = None,
    emit_ledger: bool = True,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    opener: Any = None,
    use_bandit: bool = True,
    bandit_seed: int | None = None,
    repo_stack: str | None = None,
    cost_weight: float = 1.0,
    latency_weight: float = 0.01,
    ops_dir: str | Path | None = None,
    epistemic_uncertainty: float | None = None,
    calibration_outcomes_path: str | Path | None = None,
    ledger_in_path: str | Path | None = None,
) -> TransmissionDecision:
    """Select the optimal gear and safe model for a task launch."""
    loaded_cfg = cfg if cfg is not None else _config_loader.load_config(cwd)
    norm_level = _normalize_level(level)
    norm_role = str(role or "").strip().lower() or "worker"
    signals = extract_task_signals(
        level=norm_level,
        role=norm_role,
        title=title,
        brief_text=brief_text,
        owned_globs=owned_globs,
        retry_count=retry_count,
    )
    tier_range, dropped_banned = _build_safe_tier_range(level=norm_level, cfg=loaded_cfg)
    min_gear, max_gear = _resolve_gear_envelope(loaded_cfg)

    source = "deterministic_fallback"
    confidence: float | None = None
    jev_call_id: str | None = None
    latency_ms = 0
    rationale = ""
    clamped = False
    chosen_gear = "cruise"
    context_key: str | None = None
    posterior_mean: float | None = None
    sampled_utility: float | None = None
    bandit_source: str | None = None
    routing_engine: str | None = None
    routing_ledger_samples = 0

    eff_ops_dir = (
        Path(ops_dir)
        if ops_dir is not None
        else (Path(cwd) / ".ops" if cwd is not None else Path.cwd() / ".ops")
    )
    allow_bandit_ledger = bool(emit_ledger and ops_dir is not None)
    eff_uncertainty = _derive_epistemic_uncertainty(
        epistemic_uncertainty,
        calibration_outcomes_path,
        eff_ops_dir,
    )
    speculative_fork_k = _compute_speculative_fork_k(eff_uncertainty)

    pin = str(explicit_model or "").strip()
    if pin and pin.lower() != "auto":
        allowed, reason = _is_model_allowed(pin, level=norm_level, cfg=loaded_cfg)
        chosen_gear, det_rat, _ = deterministic_gear_score(
            level=norm_level,
            role=norm_role,
            title=title,
            brief_text=brief_text,
            owned_globs=owned_globs,
            retry_count=retry_count,
            signals=signals,
        )
        chosen_gear, gear_clamped = _clamp_gear_local(chosen_gear, min_gear, max_gear, loaded_cfg)
        clamped = gear_clamped
        if allowed:
            selected_model = pin
            source = "explicit_pin"
            rationale = f"explicit_pin={pin} ({det_rat})"
        else:
            if pin not in dropped_banned:
                dropped_banned.append(pin)
            selected_model, model_clamped = _select_model_for_gear(
                chosen_gear,
                level=norm_level,
                tier_range=tier_range,
                cfg=loaded_cfg,
                dropped_banned=dropped_banned,
            )
            clamped = True or model_clamped
            source = "explicit_pin"
            rationale = f"explicit_pin={pin} rejected ({reason}); clamped to {selected_model}"
    else:
        req = str(requested_gear or "").strip().lower()
        if req in GEAR_ORDER:
            chosen_gear, gear_clamped = _clamp_gear_local(req, min_gear, max_gear, loaded_cfg)
            clamped = gear_clamped
            source = "deterministic_fallback"
            rationale = f"requested_gear={req}" + (
                f" clamped to {chosen_gear}" if gear_clamped else ""
            )
        else:
            jev_res: dict[str, Any] | None = None
            if use_jev:
                jev_res = classify_task_gear(
                    level=norm_level,
                    role=norm_role,
                    title=title,
                    brief_text=brief_text,
                    owned_globs=owned_globs,
                    retry_count=retry_count,
                    signals=signals,
                    tier_range=tier_range,
                    cfg=loaded_cfg,
                    cwd=cwd,
                    timeout_s=timeout_s,
                    opener=opener,
                )
            det_gear, det_rat, _ = deterministic_gear_score(
                level=norm_level,
                role=norm_role,
                title=title,
                brief_text=brief_text,
                owned_globs=owned_globs,
                retry_count=retry_count,
                signals=signals,
            )
            jev_ok = bool(jev_res and jev_res.get("ok"))
            complexity_bucket = (
                normalize_complexity_bucket(str(jev_res["gear"]))
                if jev_ok and jev_res is not None
                else normalize_complexity_bucket(det_gear)
            )
            eff_repo_stack = (
                str(repo_stack).strip().lower()
                if repo_stack is not None and str(repo_stack).strip()
                else infer_repo_stack(owned_globs=owned_globs, cwd=cwd)
            )

            bandit_sel: Any = None
            if use_bandit:
                bandit = ContextualThompsonBandit(
                    ops_dir=Path(ops_dir) if allow_bandit_ledger else None
                )
                if eff_ops_dir.is_dir():
                    bandit.ingest_ops_dir(eff_ops_dir)
                if not allow_bandit_ledger:
                    bandit._record_route = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
                if ledger_in_path is not None:
                    try:
                        same_ledger = (
                            Path(ledger_in_path).resolve()
                            == (eff_ops_dir / "routing_ledger.jsonl").resolve()
                        )
                    except OSError:
                        same_ledger = Path(ledger_in_path) == (eff_ops_dir / "routing_ledger.jsonl")
                    if not same_ledger:
                        bandit.ingest_routing_ledger(ledger_in_path)
                routing_ledger_samples = int(getattr(bandit, "routing_ledger_samples", 0))
                bandit_sel = bandit.select(
                    level=norm_level,
                    role=norm_role,
                    complexity_bucket=complexity_bucket,
                    repo_stack=eff_repo_stack,
                    min_gear=min_gear,
                    max_gear=max_gear,
                    seed=bandit_seed,
                    cost_weight=cost_weight,
                    latency_weight=latency_weight,
                    cfg=loaded_cfg,
                    epistemic_uncertainty=eff_uncertainty,
                )
                context_key = bandit_sel.context_key
                posterior_mean = bandit_sel.posterior_mean
                sampled_utility = bandit_sel.sampled_utility
                bandit_source = (
                    "thompson_empirical"
                    if bandit_sel.has_empirical_evidence
                    else "thompson_prior"
                )
                routing_engine = bandit_source

            shifted_for_uncertainty = bool(
                bandit_sel is not None and getattr(bandit_sel, "shifted_for_uncertainty", False)
            )
            if bandit_sel is not None and (
                bandit_sel.has_empirical_evidence or shifted_for_uncertainty
            ):
                raw_gear = str(bandit_sel.selected_gear)
                safety_floor_clamped = False
                if det_gear == "overdrive" and GEAR_ORDER.index(raw_gear) < GEAR_ORDER.index(
                    "overdrive"
                ):
                    raw_gear = "overdrive"
                    safety_floor_clamped = True
                chosen_gear, gear_clamped = _clamp_gear_local(
                    raw_gear, min_gear, max_gear, loaded_cfg
                )
                clamped = gear_clamped or safety_floor_clamped
                if jev_ok and jev_res is not None:
                    source = "thompson+jev_hosted"
                    confidence = jev_res.get("confidence")
                    jev_call_id = jev_res.get("jev_call_id")
                    latency_ms = int(jev_res.get("latency_ms") or 0)
                    jev_rat = str(jev_res.get("rationale") or "")
                    rationale = (
                        f"thompson+jev_hosted: bandit={bandit_sel.selected_gear} "
                        f"(ctx={context_key}, obs={bandit_sel.observations}, "
                        f"post_mean={posterior_mean}) | {jev_rat}"
                    )
                else:
                    source = "deterministic_fallback"
                    latency_ms = int((jev_res or {}).get("latency_ms") or 0)
                    jev_reason = str((jev_res or {}).get("reason") or "")
                    label = (
                        "thompson_empirical"
                        if bandit_sel.has_empirical_evidence
                        else "thompson_uncertainty_shift"
                    )
                    rationale = (
                        f"{label}: bandit={bandit_sel.selected_gear} "
                        f"(ctx={context_key}, obs={bandit_sel.observations}, "
                        f"post_mean={posterior_mean})"
                    )
                    if jev_reason:
                        rationale = f"{rationale} [jev={jev_reason}]"
                if shifted_for_uncertainty:
                    rationale = f"{rationale} [epistemic_uncertainty={eff_uncertainty}]"
                if safety_floor_clamped:
                    rationale = f"{rationale} [safety_floor=overdrive]"
                if gear_clamped:
                    rationale = f"{rationale} (clamped {raw_gear}->{chosen_gear})"
            elif jev_ok and jev_res is not None:
                raw_gear = str(jev_res["gear"])
                chosen_gear, gear_clamped = _clamp_gear_local(
                    raw_gear, min_gear, max_gear, loaded_cfg
                )
                clamped = gear_clamped
                source = "jev_hosted"
                confidence = jev_res.get("confidence")
                jev_call_id = jev_res.get("jev_call_id")
                latency_ms = int(jev_res.get("latency_ms") or 0)
                rationale = str(jev_res.get("rationale") or "")
                if gear_clamped:
                    rationale = f"{rationale} (clamped {raw_gear}->{chosen_gear})"
            else:
                raw_gear = det_gear
                chosen_gear, gear_clamped = _clamp_gear_local(
                    raw_gear, min_gear, max_gear, loaded_cfg
                )
                clamped = gear_clamped
                source = "deterministic_fallback"
                latency_ms = int((jev_res or {}).get("latency_ms") or 0)
                jev_reason = str((jev_res or {}).get("reason") or "")
                rationale = det_rat if not jev_reason else f"{det_rat} [jev={jev_reason}]"

        selected_model, model_clamped = _select_model_for_gear(
            chosen_gear,
            level=norm_level,
            tier_range=tier_range,
            cfg=loaded_cfg,
            dropped_banned=dropped_banned,
        )
        if model_clamped:
            clamped = True

    ts = _utc_now_iso()
    decision = TransmissionDecision(
        gear=chosen_gear,
        selected_model=selected_model,
        level=norm_level,
        role=norm_role,
        tier_range=tier_range,
        source=source,
        confidence=confidence,
        jev_call_id=jev_call_id,
        latency_ms=latency_ms,
        rationale=rationale,
        dropped_banned=dropped_banned,
        clamped=clamped,
        signals=signals,
        timestamp_utc=ts,
        context_key=context_key,
        posterior_mean=posterior_mean,
        sampled_utility=sampled_utility,
        selected_gear=chosen_gear,
        bandit_source=bandit_source,
        routing_engine=routing_engine,
        epistemic_uncertainty=eff_uncertainty,
        speculative_fork_k=speculative_fork_k,
        routing_ledger_samples=routing_ledger_samples,
    )

    ledger_record: dict[str, Any] = {
        "schema": LEDGER_SCHEMA,
        "timestamp_utc": ts,
        "level": norm_level,
        "role": norm_role,
        "gear": chosen_gear,
        "selected_gear": chosen_gear,
        "selected_model": selected_model,
        "tier_range": tier_range,
        "source": source,
        "bandit_source": bandit_source,
        "routing_engine": routing_engine,
        "context_key": context_key,
        "posterior_mean": posterior_mean,
        "sampled_utility": sampled_utility,
        "epistemic_uncertainty": eff_uncertainty,
        "speculative_fork_k": speculative_fork_k,
        "routing_ledger_samples": routing_ledger_samples,
        "jev_call_id": jev_call_id,
        "latency_ms": latency_ms,
        "rationale": rationale,
        "confidence": confidence,
        "dropped_banned": dropped_banned,
        "clamped": clamped,
        "slot": slot,
        "epic": epic,
    }
    _append_routing_ledger(
        ledger_record,
        ledger_path=ledger_path,
        cwd=cwd,
        emit_ledger=emit_ledger,
    )
    return decision


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.auto_transmission",
        description="Classify a task into a transmission gear and safe model.",
    )
    parser.add_argument("--level", required=True, help="Tier level (l0, l1, l2, l3, worker, peer_sniper)")
    parser.add_argument("--role", default="worker", help="Agent role name")
    parser.add_argument("--title", default="", help="Task title")
    parser.add_argument("--brief", default="", help="Task brief text")
    parser.add_argument("--globs", default="", help="Comma-separated owned globs")
    parser.add_argument("--retry-count", type=int, default=0, help="Prior retry count")
    parser.add_argument("--explicit-model", default="", help="Optional explicit model pin")
    parser.add_argument("--gear", default="", help="Optional requested gear override")
    parser.add_argument("--slot", default=None, help="Optional slot label for ledger")
    parser.add_argument("--epic", default=None, help="Optional epic id for ledger")
    parser.add_argument("--cwd", default=None, help="Working directory for config and .ops/")
    parser.add_argument("--no-jev", action="store_true", help="Skip hosted jev-1.16.0 call")
    parser.add_argument("--no-ledger", action="store_true", help="Do not append routing ledger")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    cwd = args.cwd if args.cwd is not None else os.getcwd()
    decision = select_transmission_gear_and_model(
        level=args.level,
        role=args.role,
        title=args.title,
        brief_text=args.brief,
        owned_globs=args.globs,
        retry_count=args.retry_count,
        cwd=cwd,
        use_jev=not args.no_jev,
        explicit_model=args.explicit_model,
        requested_gear=args.gear or None,
        slot=args.slot,
        epic=args.epic,
        emit_ledger=not args.no_ledger,
    )
    if args.json:
        sys.stdout.write(json.dumps(decision.to_dict(), ensure_ascii=False, indent=2) + "\n")
    else:
        line = (
            f"[auto-transmission] gear={decision.gear} "
            f"model={decision.selected_model} via {decision.source}"
        )
        if decision.source == "jev_hosted":
            extras = [f"latency_ms={decision.latency_ms}"]
            if decision.jev_call_id:
                extras.append(f"call_id={decision.jev_call_id}")
            line += " (" + ", ".join(extras) + ")"
        sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
