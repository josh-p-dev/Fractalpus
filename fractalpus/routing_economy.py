"""Routing Economy: Discounted LinUCB + Lagrangian Budget Dual + DR-OPE Promotion Gate.

Pure Python 3.10+ standard library implementation (`python -I` compatible, `<1ms` per decision).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import random
import sqlite3
import tempfile
import time
from typing import Any, Callable, Iterator, Mapping, Sequence

from fractalpus.budget.ledger import (
    HOSTED_JEV_PRICING_BASIS as HOSTED_JEV_PRICING_BASIS,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)

logger = logging.getLogger(__name__)

LAST_CONTEXT_FALLBACK_REASON: str | None = None
CONTEXT_FALLBACK_COUNT: int = 0

JEV_HOSTED_MODEL_ID: str = "jev-1.16.0"
JEV_PRICING_PROFILE_NAME: str = "TypeSafe Std 2027"
JEV_INPUT_USD_PER_1M_TOKENS: float = TYPESAFE_STD_2027_INPUT_USD_PER_1M
JEV_INPUT_USD_PER_TOKEN: float = TYPESAFE_STD_2027_INPUT_USD_PER_1M / 1_000_000
JEV_OUTPUT_USD_PER_1M_TOKENS: float = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
JEV_OUTPUT_USD_PER_TOKEN: float = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M / 1_000_000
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
    """Estimate hosted TypeSafe Std 2027 cost in USD for `jev-1.16.0`."""
    return float(
        estimate_hosted_jev_cost_usd(
            max(0, int(input_tokens)),
            max(0, int(output_tokens)),
        )
        or 0.0
    )

try:
    from fractalpus.storage_io import (
        atomic_write_json as _sio_atomic_write_json,
        file_lock as _sio_file_lock,
        locked_append_jsonl as _sio_locked_append_jsonl,
        sha256_canonical as _sio_sha256_canonical,
    )
    _HAS_STORAGE_IO = True
except ImportError:
    _HAS_STORAGE_IO = False

try:
    from fractalpus.causal_replay import OPEResult
except ImportError:  # pragma: no cover
    @dataclass(frozen=True)
    class OPEResult:  # type: ignore[no-redef]
        value_estimate: float = 0.0
        ci_low: float = 0.0
        ci_high: float = 0.0
        ess: float = 0.0
        verdict: str = "REJECTED"


class HarnessKind(str, Enum):
    """Execution harness kind for a routing arm."""

    LOCAL_JEV = "local_jev"
    GEMINI = "gemini"
    ASTRA = "astra"


@dataclass(frozen=True)
class ArmSpec:
    """Specification of a routable model/tool arm."""

    arm_id: str
    harness: HarnessKind
    model_or_tool: str
    cost_units: float
    base_quality: float
    min_risk_floor: float
    max_risk_ceiling: float
    effort: str | None = None
    max_passes_per_pr: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "harness": self.harness.value,
            "model_or_tool": self.model_or_tool,
            "cost_units": float(self.cost_units),
            "base_quality": float(self.base_quality),
            "min_risk_floor": float(self.min_risk_floor),
            "max_risk_ceiling": float(self.max_risk_ceiling),
            "effort": self.effort,
            "max_passes_per_pr": int(self.max_passes_per_pr),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ArmSpec:
        return cls(
            arm_id=str(data["arm_id"]),
            harness=HarnessKind(str(data["harness"])),
            model_or_tool=str(data["model_or_tool"]),
            cost_units=float(data["cost_units"]),
            base_quality=float(data["base_quality"]),
            min_risk_floor=float(data["min_risk_floor"]),
            max_risk_ceiling=float(data["max_risk_ceiling"]),
            effort=str(data["effort"]) if data.get("effort") is not None else None,
            max_passes_per_pr=int(data.get("max_passes_per_pr", 1)),
        )


DEFAULT_ARMS: tuple[ArmSpec, ...] = (
    ArmSpec(
        arm_id="local_jev_rule",
        harness=HarnessKind.LOCAL_JEV,
        model_or_tool="local_jev_rule",
        cost_units=0.0,
        base_quality=0.55,
        min_risk_floor=0.0,
        max_risk_ceiling=0.45,
        effort=None,
        max_passes_per_pr=1,
    ),
    ArmSpec(
        arm_id="gemini_helium_low",
        harness=HarnessKind.GEMINI,
        model_or_tool="gemini-helium-low",
        cost_units=0.2,
        base_quality=0.68,
        min_risk_floor=0.0,
        max_risk_ceiling=0.70,
        effort="low",
        max_passes_per_pr=1,
    ),
    ArmSpec(
        arm_id="gemini_helium_medium",
        harness=HarnessKind.GEMINI,
        model_or_tool="gemini-helium-medium",
        cost_units=0.5,
        base_quality=0.78,
        min_risk_floor=0.10,
        max_risk_ceiling=0.85,
        effort="medium",
        max_passes_per_pr=1,
    ),
    ArmSpec(
        arm_id="gemini_helium_high",
        harness=HarnessKind.GEMINI,
        model_or_tool="gemini-helium-high",
        cost_units=0.9,
        base_quality=0.84,
        min_risk_floor=0.20,
        max_risk_ceiling=0.95,
        effort="high",
        max_passes_per_pr=1,
    ),
    ArmSpec(
        arm_id="gemini_neon_high",
        harness=HarnessKind.GEMINI,
        model_or_tool="gemini-4-neon-high",
        cost_units=1.5,
        base_quality=0.88,
        min_risk_floor=0.30,
        max_risk_ceiling=1.0,
        effort="high",
        max_passes_per_pr=1,
    ),
)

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

_TIER_ORDER: tuple[str, ...] = ("worker", "l3_subagent", "l3", "l2", "l1", "l0")
_TIER_DEFAULTS: dict[str, dict[str, Any]] = {
    "worker": {
        "cost_units": 0.2,
        "base_quality": 0.68,
        "min_risk_floor": 0.0,
        "max_risk_ceiling": 0.70,
        "effort": "low",
    },
    "l3_subagent": {
        "cost_units": 0.25,
        "base_quality": 0.70,
        "min_risk_floor": 0.0,
        "max_risk_ceiling": 0.72,
        "effort": "low",
    },
    "l3": {
        "cost_units": 0.5,
        "base_quality": 0.78,
        "min_risk_floor": 0.10,
        "max_risk_ceiling": 0.85,
        "effort": "medium",
    },
    "l2": {
        "cost_units": 0.6,
        "base_quality": 0.80,
        "min_risk_floor": 0.10,
        "max_risk_ceiling": 0.90,
        "effort": "medium",
    },
    "l1": {
        "cost_units": 0.9,
        "base_quality": 0.84,
        "min_risk_floor": 0.20,
        "max_risk_ceiling": 0.95,
        "effort": "high",
    },
    "l0": {
        "cost_units": 1.5,
        "base_quality": 0.88,
        "min_risk_floor": 0.30,
        "max_risk_ceiling": 1.0,
        "effort": "high",
    },
}


def _normalize_str_list(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = item.strip().lower()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def _union_str_list(base: Sequence[str], extra: Sequence[str]) -> list[str]:
    merged: list[str] = []
    for src in (base, extra):
        for item in src:
            cleaned = str(item).strip().lower()
            if cleaned and cleaned not in merged:
                merged.append(cleaned)
    return merged


def _normalize_allow_overrides(raw: Any) -> list[str] | dict[str, list[str]]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return _normalize_str_list(raw)
    if isinstance(raw, Mapping):
        out: dict[str, list[str]] = {}
        for k, v in raw.items():
            key = str(k).strip().lower()
            if not key:
                continue
            vals = _normalize_str_list(v)
            if vals or isinstance(v, (list, tuple)):
                out[key] = vals
        return out
    return []


def _flatten_allow_overrides(
    raw: Any,
    *,
    is_child: bool = True,
    level: str | None = None,
) -> list[str]:
    norm = _normalize_allow_overrides(raw)
    if isinstance(norm, list):
        return norm
    eff_level = str(level).strip().lower() if level is not None and str(level).strip() else None
    out: list[str] = []
    for k, vals in norm.items():
        if k == "*":
            out = _union_str_list(out, vals)
        elif eff_level is not None:
            if k == eff_level:
                out = _union_str_list(out, vals)
        elif is_child and k != "l0":
            out = _union_str_list(out, vals)
        elif not is_child and k == "l0":
            out = _union_str_list(out, vals)
    return out


def _normalize_banned_models(raw: Any) -> dict[str, Any]:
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
            "universal_substrings": _normalize_str_list(raw),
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
        "universal_substrings": _normalize_str_list(raw.get("universal_substrings")),
        "child_only_substrings": _normalize_str_list(raw.get("child_only_substrings")),
        "unban_substrings": _normalize_str_list(raw.get("unban_substrings")),
        "child_only_unban_substrings": _normalize_str_list(raw.get("child_only_unban_substrings")),
        "allow_overrides": _normalize_allow_overrides(raw.get("allow_overrides")),
    }


def _apply_banned_models_layer(base_raw: Any, override_raw: Any) -> dict[str, Any]:
    norm_base = _normalize_banned_models(base_raw)
    norm_ov = _normalize_banned_models(override_raw)
    if norm_ov["mode"] == "replace":
        univ = list(norm_ov["universal_substrings"])
        child = list(norm_ov["child_only_substrings"])
        ov_allow = norm_ov["allow_overrides"]
        allow: list[str] | dict[str, list[str]] = (
            {k: list(v) for k, v in ov_allow.items()}
            if isinstance(ov_allow, dict)
            else list(ov_allow)
        )
    else:
        univ = _union_str_list(
            norm_base["universal_substrings"],
            norm_ov["universal_substrings"],
        )
        child = _union_str_list(
            norm_base["child_only_substrings"],
            norm_ov["child_only_substrings"],
        )
        base_allow = norm_base["allow_overrides"]
        ov_allow = norm_ov["allow_overrides"]
        if isinstance(base_allow, dict) and isinstance(ov_allow, dict):
            allow_dict: dict[str, list[str]] = {k: list(v) for k, v in base_allow.items()}
            for k, v in ov_allow.items():
                allow_dict[k] = _union_str_list(allow_dict.get(k, []), v)
            allow = allow_dict
        elif isinstance(base_allow, dict) and isinstance(ov_allow, list):
            allow_dict = {k: list(v) for k, v in base_allow.items()}
            if ov_allow:
                allow_dict["*"] = _union_str_list(allow_dict.get("*", []), ov_allow)
            allow = allow_dict
        elif isinstance(base_allow, list) and isinstance(ov_allow, dict):
            allow_dict = {k: list(v) for k, v in ov_allow.items()}
            if base_allow:
                allow_dict["*"] = _union_str_list(allow_dict.get("*", []), base_allow)
            allow = allow_dict
        else:
            allow = _union_str_list(base_allow, ov_allow)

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


def _deep_merge_config(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = dict(base)
    for k, v in override.items():
        if k == "banned_models":
            if v is None:
                continue
            out["banned_models"] = _apply_banned_models_layer(out.get("banned_models"), v)
        elif isinstance(v, Mapping) and isinstance(out.get(k), Mapping):
            out[k] = _deep_merge_config(out[k], v)
        elif isinstance(v, dict):
            out[k] = json.loads(json.dumps(v))
        elif isinstance(v, list):
            out[k] = json.loads(json.dumps(v))
        else:
            out[k] = v
    return out


def _find_repo_root(start: Path) -> Path | None:
    try:
        cur = start.resolve()
    except OSError:
        return None
    if cur.is_file():
        cur = cur.parent
    for anc in (cur, *cur.parents):
        if (anc / ".ops").is_dir() or (anc / ".git").exists():
            return anc
    return None


def _resolve_primary_repo_root(repo_root: Path) -> Path | None:
    """Resolve the primary repository root for a linked git worktree via `.git` `commondir`."""
    try:
        start_path = repo_root.resolve()
        if start_path.is_file():
            start_path = start_path.parent
        root_path = _find_repo_root(start_path)
        if root_path is None or not (root_path / ".git").exists():
            root_path = None
            for anc in (start_path, *start_path.parents):
                if (anc / ".git").exists():
                    root_path = anc
                    break
        if root_path is None:
            return None
        dot_git = root_path / ".git"
        if not dot_git.is_file() or dot_git.is_dir():
            return None
        dot_git_text = dot_git.read_text(encoding="utf-8-sig")
        raw_gitdir = ""
        for line in dot_git_text.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("gitdir:"):
                raw_gitdir = stripped.split(":", 1)[1].strip()
                break
        if not raw_gitdir:
            return None
        gitdir_arg = Path(raw_gitdir) if os.name == "nt" else Path(raw_gitdir.replace("\\", "/"))
        gitdir_path = (
            gitdir_arg.resolve()
            if gitdir_arg.is_absolute()
            else (root_path / gitdir_arg).resolve()
        )
        commondir_file = gitdir_path / "commondir"
        if not commondir_file.is_file():
            return None
        commondir_text = commondir_file.read_text(encoding="utf-8-sig").strip()
        if not commondir_text:
            return None
        commondir_arg = (
            Path(commondir_text) if os.name == "nt" else Path(commondir_text.replace("\\", "/"))
        )
        common_git_dir = (
            commondir_arg.resolve()
            if commondir_arg.is_absolute()
            else (gitdir_path / commondir_arg).resolve()
        )
        if not common_git_dir.is_dir() or common_git_dir.name != ".git":
            return None
        primary_root = common_git_dir.parent
        if primary_root == root_path.resolve() or not (primary_root / ".git").is_dir():
            return None
        return primary_root
    except (OSError, UnicodeError, ValueError):
        return None


def _read_config_file_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return dict(raw) if isinstance(raw, Mapping) else None


def _load_merged_config(config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Layer base `fractalpus.config.json` overlaid with `.ops/fractalpus.json` (or explicit `config`)."""
    merged: dict[str, Any] = {
        "banned_models": {
            "mode": "merge",
            "universal_substrings": list(_DEFAULT_UNIVERSAL_BANNED),
            "child_only_substrings": list(_DEFAULT_CHILD_ONLY_BANNED),
            "unban_substrings": [],
            "child_only_unban_substrings": [],
            "allow_overrides": [],
        },
        "models": {},
    }
    if config is not None:
        return _deep_merge_config(merged, config)

    module_root = Path(__file__).resolve().parent.parent
    cwd = Path.cwd()
    repo_root = _find_repo_root(cwd) or module_root
    primary_root = _resolve_primary_repo_root(repo_root)
    if primary_root is None and module_root != repo_root:
        primary_root = _resolve_primary_repo_root(module_root)

    roots_low_to_high: list[Path] = []
    for root in (module_root, primary_root, repo_root, cwd):
        if root is None:
            continue
        try:
            resolved = root.resolve()
        except OSError:
            resolved = root
        if resolved not in roots_low_to_high:
            roots_low_to_high.append(resolved)

    ordered_paths: list[Path] = []
    for root in roots_low_to_high:
        ordered_paths.append(root / "fractalpus.config.json")
        ordered_paths.append(root / ".ops" / "fractalpus.json")

    seen: set[Path] = set()
    for cfg_path in ordered_paths:
        try:
            key = cfg_path.resolve()
        except OSError:
            key = cfg_path
        if key in seen:
            continue
        seen.add(key)
        layer = _read_config_file_dict(cfg_path)
        if layer is not None:
            merged = _deep_merge_config(merged, layer)
    return merged


def _load_banned_policy_from_config(
    is_child: bool,
    config: Mapping[str, Any] | None = None,
    *,
    level: str | None = None,
) -> tuple[list[str], list[str]]:
    """Return `(banned_substrings, allow_overrides)` honoring all `banned_models` layer rules."""
    merged = _load_merged_config(config)
    bm = _normalize_banned_models(merged.get("banned_models"))
    universal = list(bm["universal_substrings"])
    child_only = list(bm["child_only_substrings"])
    banned = (
        list(dict.fromkeys(universal + child_only))
        if is_child
        else list(dict.fromkeys(universal))
    )
    allow_overrides = _flatten_allow_overrides(
        bm["allow_overrides"],
        is_child=is_child,
        level=level,
    )
    return banned, allow_overrides


def _load_banned_substrings_from_config(
    is_child: bool,
    config: Mapping[str, Any] | None = None,
) -> list[str]:
    """Load banned model substrings from merged Fractalpus config layers."""
    banned, _ = _load_banned_policy_from_config(is_child=is_child, config=config)
    return banned


def _slugify_arm_id(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in str(value).strip().lower())
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    return cleaned.strip("_") or "arm"


def _infer_effort(model_name: str, default_effort: str | None) -> str | None:
    low = model_name.strip().lower()
    for suffix in ("xhigh", "high", "medium", "low"):
        if low.endswith(f"-{suffix}") or low.endswith(f"_{suffix}"):
            return suffix
    return default_effort


def filter_allowed_arms(
    arms: Sequence[ArmSpec],
    banned_substrings: Sequence[str] | None = None,
    *,
    is_child: bool = True,
    max_astra_audits_per_pr: int = 1,
    astra_passes_used: int = 0,
    allow_overrides: Sequence[str] | Mapping[str, Sequence[str]] | None = None,
    config: Mapping[str, Any] | None = None,
    level: str | None = None,
) -> list[ArmSpec]:
    """Filter arms fail-closed against banned models and Astra per-PR pass caps."""
    if banned_substrings is None:
        banned, cfg_allow = _load_banned_policy_from_config(
            is_child=is_child,
            config=config,
            level=level,
        )
        effective_allow = _union_str_list(
            cfg_allow,
            _flatten_allow_overrides(allow_overrides, is_child=is_child, level=level),
        )
    else:
        banned = _normalize_str_list(banned_substrings)
        effective_allow = _flatten_allow_overrides(
            allow_overrides,
            is_child=is_child,
            level=level,
        )

    allowed: list[ArmSpec] = []
    for arm in arms:
        arm_id_low = arm.arm_id.lower()
        model_low = arm.model_or_tool.lower()
        override_allowed = any(
            ov and (ov == model_low or ov in model_low or ov == arm_id_low or ov in arm_id_low)
            for ov in effective_allow
        )
        if not override_allowed and any(
            sub and (sub in arm_id_low or sub in model_low) for sub in banned
        ):
            continue
        if arm.harness == HarnessKind.ASTRA:
            cap = min(int(max_astra_audits_per_pr), int(arm.max_passes_per_pr))
            if astra_passes_used >= cap:
                continue
        allowed.append(arm)
    return allowed


def build_config_driven_arms(
    config: Mapping[str, Any] | None = None,
    *,
    is_child: bool = True,
    include_deterministic_fallback: bool = True,
) -> tuple[ArmSpec, ...]:
    """Build routable arms from merged config tiers and gears with fail-closed filtering."""
    merged_cfg = _load_merged_config(config)
    models_raw = merged_cfg.get("models")
    models_cfg = models_raw if isinstance(models_raw, Mapping) else {}
    gears_raw = merged_cfg.get("gears")
    gears_cfg = gears_raw if isinstance(gears_raw, Mapping) else {}

    candidates: list[ArmSpec] = []
    if include_deterministic_fallback:
        candidates.append(
            ArmSpec(
                arm_id="local_jev_rule",
                harness=HarnessKind.LOCAL_JEV,
                model_or_tool="local_jev_rule",
                cost_units=0.0,
                base_quality=0.55,
                min_risk_floor=0.0,
                max_risk_ceiling=0.45,
                effort=None,
                max_passes_per_pr=1,
            )
        )

    seen_models: set[str] = set()

    def _add_model_candidate(raw_model: Any, tier: str) -> None:
        if not isinstance(raw_model, str):
            return
        model_name = raw_model.strip()
        if not model_name:
            return
        model_key = model_name.lower()
        if model_key in seen_models:
            return
        # Never treat a hosted model as deterministic rule fallback or zero-cost.
        if model_key == "local_jev_rule":
            return
        seen_models.add(model_key)
        spec = _TIER_DEFAULTS[tier]
        harness = HarnessKind.ASTRA if "astra" in model_key else HarnessKind.GEMINI
        if model_key == JEV_HOSTED_MODEL_ID or model_key.startswith("jev-"):
            cost_units = max(1e-6, float(JEV_INPUT_USD_PER_1M_TOKENS))
        else:
            cost_units = max(1e-6, float(spec["cost_units"]))
        candidates.append(
            ArmSpec(
                arm_id=_slugify_arm_id(model_name),
                harness=harness,
                model_or_tool=model_name,
                cost_units=cost_units,
                base_quality=float(spec["base_quality"]),
                min_risk_floor=float(spec["min_risk_floor"]),
                max_risk_ceiling=float(spec["max_risk_ceiling"]),
                effort=_infer_effort(model_name, spec["effort"]),
                max_passes_per_pr=1,
            )
        )

    for tier in _TIER_ORDER:
        _add_model_candidate(models_cfg.get(tier), tier)

    gear_keys: list[str] = [g for g in ("eco", "cruise", "high", "overdrive") if g in gears_cfg]
    gear_keys.extend(sorted(str(k) for k in gears_cfg.keys() if k not in gear_keys))
    for gear_name in gear_keys:
        gdef = gears_cfg.get(gear_name)
        if not isinstance(gdef, Mapping):
            continue
        g_models = gdef.get("models")
        if not isinstance(g_models, Mapping):
            continue
        for tier in _TIER_ORDER:
            raw_entry = g_models.get(tier)
            if isinstance(raw_entry, str):
                _add_model_candidate(raw_entry, tier)
            elif isinstance(raw_entry, (list, tuple)):
                for item in raw_entry:
                    _add_model_candidate(item, tier)

    filtered = filter_allowed_arms(candidates, is_child=is_child, config=merged_cfg)
    return tuple(filtered)


def _solve_linear(a: list[list[float]], b: list[float]) -> list[float]:
    """Solve A x = b for small dense systems using Gaussian elimination with partial pivoting."""
    n = len(b)
    aug = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        pivot_row = col
        max_val = abs(aug[col][col])
        for r in range(col + 1, n):
            val = abs(aug[r][col])
            if val > max_val:
                max_val = val
                pivot_row = r
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
        diag = aug[col][col]
        if abs(diag) < 1e-12:
            diag = 1e-12 if diag >= 0.0 else -1e-12
            aug[col][col] = diag
        inv_diag = 1.0 / diag
        for j in range(col, n + 1):
            aug[col][j] *= inv_diag
        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor == 0.0:
                continue
            for j in range(col, n + 1):
                aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def _dot(u: Sequence[float], v: Sequence[float]) -> float:
    return sum(ui * vi for ui, vi in zip(u, v))


def _sha256_canonical(payload: Any) -> str:
    if _HAS_STORAGE_IO:
        return _sio_sha256_canonical(payload)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@contextmanager
def _file_lock(path: Path, timeout_s: float = 10.0, stale_s: float = 60.0) -> Iterator[None]:
    """Cross-process Windows-safe lockfile using O_CREAT | O_EXCL with stale recovery."""
    if _HAS_STORAGE_IO:
        with _sio_file_lock(path, timeout_s=timeout_s, stale_s=stale_s):
            yield
        return

    path = Path(path)
    lock_path = path.with_name(f"{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + float(timeout_s)
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"{os.getpid()} {time.time():.6f}\n".encode("ascii"))
            except OSError:
                pass
            break
        except FileExistsError:
            try:
                stat = lock_path.stat()
                if (time.time() - stat.st_mtime) > float(stale_s):
                    try:
                        os.unlink(lock_path)
                    except OSError:
                        pass
                    continue
            except OSError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock {lock_path}")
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
            os.unlink(lock_path)
        except OSError:
            pass


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    if _HAS_STORAGE_IO:
        _sio_atomic_write_json(path, payload)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _locked_append_jsonl(path: Path, payload: Mapping[str, Any]) -> None:
    if _HAS_STORAGE_IO:
        _sio_locked_append_jsonl(path, payload)
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
    with _file_lock(path):
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())


def _sqlite_write_state(path: Path, key: str, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS routing_state (key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO routing_state (key, payload) VALUES (?, ?)",
            (key, json.dumps(payload, sort_keys=True)),
        )
        conn.commit()
    finally:
        conn.close()


def _sqlite_read_state(path: Path, key: str) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        row = conn.execute(
            "SELECT payload FROM routing_state WHERE key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        data = json.loads(str(row[0]))
        return dict(data) if isinstance(data, Mapping) else None
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()


class DiscountedLinUCB:
    """Pure-stdlib Discounted LinUCB contextual bandit (7x7 default)."""

    def __init__(
        self,
        dim: int = 7,
        alpha: float = 1.0,
        l2_reg: float = 1.0,
        gamma: float = 0.98,
        arms: Sequence[str | ArmSpec] | None = None,
    ) -> None:
        if dim <= 0:
            raise ValueError("dim must be positive")
        self.dim = int(dim)
        self.alpha = float(alpha)
        self.l2_reg = float(l2_reg)
        self.gamma = float(gamma)
        self._A: dict[str, list[list[float]]] = {}
        self._b: dict[str, list[float]] = {}
        self._A_inv: dict[str, list[list[float]]] = {}
        self._theta: dict[str, list[float]] = {}
        if arms is not None:
            for item in arms:
                arm_id = item.arm_id if isinstance(item, ArmSpec) else str(item)
                self._ensure_arm(arm_id)

    def _recompute_cache(self, arm_id: str) -> None:
        a_mat = self._A[arm_id]
        b_vec = self._b[arm_id]
        self._theta[arm_id] = _solve_linear(a_mat, b_vec)
        inv_cols: list[list[float]] = []
        for j in range(self.dim):
            e_j = [1.0 if i == j else 0.0 for i in range(self.dim)]
            inv_cols.append(_solve_linear(a_mat, e_j))
        self._A_inv[arm_id] = [
            [inv_cols[j][i] for j in range(self.dim)]
            for i in range(self.dim)
        ]

    def _ensure_arm(self, arm_id: str) -> None:
        if arm_id not in self._A:
            self._A[arm_id] = [
                [self.l2_reg if i == j else 0.0 for j in range(self.dim)]
                for i in range(self.dim)
            ]
            self._b[arm_id] = [0.0 for _ in range(self.dim)]
            inv_reg = 1.0 / self.l2_reg
            self._A_inv[arm_id] = [
                [inv_reg if i == j else 0.0 for j in range(self.dim)]
                for i in range(self.dim)
            ]
            self._theta[arm_id] = [0.0 for _ in range(self.dim)]

    def _normalize_x(self, x: Sequence[float]) -> list[float]:
        if len(x) != self.dim:
            raise ValueError(f"Expected context vector of dim {self.dim}, got {len(x)}")
        return [float(v) for v in x]

    def score_arm(self, arm_id: str, x: Sequence[float]) -> float:
        """Compute UCB score for a single arm."""
        self._ensure_arm(arm_id)
        xv = self._normalize_x(x)
        theta = self._theta[arm_id]
        a_inv = self._A_inv[arm_id]
        mean = _dot(theta, xv)
        var = 0.0
        for i in range(self.dim):
            xi = xv[i]
            if xi != 0.0:
                var += xi * _dot(a_inv[i], xv)
        return mean + self.alpha * math.sqrt(max(0.0, var))

    def score(self, x: Sequence[float]) -> dict[str, float]:
        """Compute UCB scores for all registered arms."""
        xv = self._normalize_x(x)
        return {arm_id: self.score_arm(arm_id, xv) for arm_id in self._A}

    def update(self, arm_id: str, x: Sequence[float], reward: float) -> None:
        """Update arm sufficient statistics with exponential discounting."""
        self._ensure_arm(arm_id)
        xv = self._normalize_x(x)
        r = float(reward)
        a_mat = self._A[arm_id]
        b_vec = self._b[arm_id]
        g = self.gamma
        reg_floor = (1.0 - g) * self.l2_reg
        for i in range(self.dim):
            xi = xv[i]
            b_vec[i] = g * b_vec[i] + r * xi
            row = a_mat[i]
            for j in range(self.dim):
                row[j] = g * row[j] + xi * xv[j]
                if i == j:
                    row[j] += reg_floor
        self._recompute_cache(arm_id)

    def apply_release_decay(self, factor: float = 0.85) -> dict[str, Any]:
        """Shrink all arm posteriors toward the L2 prior after a model/release shift."""
        if isinstance(factor, bool) or not isinstance(factor, (int, float)):
            raise ValueError(f"factor must be a finite number in (0, 1], got {factor!r}")
        f = float(factor)
        if not math.isfinite(f) or f <= 0.0 or f > 1.0:
            raise ValueError(f"factor must be finite and satisfy 0.0 < factor <= 1.0, got {f!r}")
        reg_floor = (1.0 - f) * self.l2_reg
        for arm_id in self._A:
            a_mat = self._A[arm_id]
            b_vec = self._b[arm_id]
            for i in range(self.dim):
                b_vec[i] *= f
                row = a_mat[i]
                for j in range(self.dim):
                    row[j] = f * row[j] + (reg_floor if i == j else 0.0)
            self._recompute_cache(arm_id)
        return {
            "factor": f,
            "arms_decayed": len(self._A),
            "arm_ids": sorted(self._A),
        }

    def seed_cold_start_prior(
        self,
        arm_id: str,
        prior_theta: Sequence[float],
        prior_strength: float = 1.0,
    ) -> None:
        """Seed an arm with a Gaussian prior centered at `prior_theta` with precision `prior_strength`."""
        if isinstance(prior_strength, bool) or not isinstance(prior_strength, (int, float)):
            raise ValueError(f"prior_strength must be a positive finite number, got {prior_strength!r}")
        strength = float(prior_strength)
        if not math.isfinite(strength) or strength <= 0.0:
            raise ValueError(f"prior_strength must be finite and > 0.0, got {strength!r}")
        pt = self._normalize_x(prior_theta)
        if not all(math.isfinite(v) for v in pt):
            raise ValueError("prior_theta entries must all be finite")
        self._ensure_arm(arm_id)
        a_mat = self._A[arm_id]
        b_vec = self._b[arm_id]
        for i in range(self.dim):
            a_mat[i][i] += strength
            b_vec[i] += strength * pt[i]
        self._recompute_cache(arm_id)

    @staticmethod
    def _cholesky_with_jitter(sym: list[list[float]]) -> list[list[float]] | None:
        n = len(sym)
        for jitter in (0.0, 1e-9, 1e-6, 1e-4, 1e-2):
            chol = [[0.0] * n for _ in range(n)]
            ok = True
            for i in range(n):
                for j in range(i + 1):
                    acc = sym[i][j] + (jitter if i == j else 0.0)
                    for k in range(j):
                        acc -= chol[i][k] * chol[j][k]
                    if i == j:
                        if acc <= 0.0 or not math.isfinite(acc):
                            ok = False
                            break
                        chol[i][j] = math.sqrt(acc)
                    else:
                        chol[i][j] = acc / chol[j][j]
                if not ok:
                    break
            if ok:
                return chol
        return None

    def sample_arm(
        self,
        arm_id: str,
        x: Sequence[float],
        *,
        rng: random.Random | None = None,
        scale: float = 0.25,
    ) -> float:
        """Pure-stdlib Cholesky Thompson sample from N(theta, scale^2 * A_inv)."""
        if isinstance(scale, bool) or not isinstance(scale, (int, float)):
            raise ValueError(f"scale must be a finite number >= 0.0, got {scale!r}")
        sc = float(scale)
        if not math.isfinite(sc) or sc < 0.0:
            raise ValueError(f"scale must be finite and >= 0.0, got {sc!r}")
        self._ensure_arm(arm_id)
        xv = self._normalize_x(x)
        theta = self._theta[arm_id]
        if sc == 0.0:
            return _dot(theta, xv)
        gen = rng if rng is not None else random.Random()
        a_inv = self._A_inv[arm_id]
        n = self.dim
        sym = [
            [0.5 * (a_inv[i][j] + a_inv[j][i]) for j in range(n)]
            for i in range(n)
        ]
        chol = self._cholesky_with_jitter(sym)
        z = [gen.gauss(0.0, 1.0) for _ in range(n)]
        if chol is not None:
            sampled_theta = [
                theta[i] + sc * sum(chol[i][k] * z[k] for k in range(i + 1))
                for i in range(n)
            ]
        else:
            sampled_theta = [
                theta[i] + sc * math.sqrt(max(0.0, sym[i][i])) * z[i]
                for i in range(n)
            ]
        return _dot(sampled_theta, xv)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dim": self.dim,
            "alpha": self.alpha,
            "l2_reg": self.l2_reg,
            "gamma": self.gamma,
            "arms": {
                arm_id: {
                    "A": [row[:] for row in self._A[arm_id]],
                    "b": self._b[arm_id][:],
                }
                for arm_id in sorted(self._A)
            },
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DiscountedLinUCB:
        obj = cls(
            dim=int(data["dim"]),
            alpha=float(data["alpha"]),
            l2_reg=float(data["l2_reg"]),
            gamma=float(data["gamma"]),
        )
        arms_raw = data.get("arms", {})
        if isinstance(arms_raw, Mapping):
            for arm_id, state in arms_raw.items():
                if not isinstance(state, Mapping):
                    continue
                obj._A[str(arm_id)] = [[float(v) for v in row] for row in state["A"]]
                obj._b[str(arm_id)] = [float(v) for v in state["b"]]
                obj._recompute_cache(str(arm_id))
        return obj

    def save(self, path: str | Path) -> None:
        target = Path(path)
        payload = self.to_dict()
        if target.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
            _sqlite_write_state(target, "discounted_linucb", payload)
        else:
            with _file_lock(target):
                _atomic_write_json(target, payload)

    @classmethod
    def load(cls, path: str | Path) -> DiscountedLinUCB:
        target = Path(path)
        if target.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
            data = _sqlite_read_state(target, "discounted_linucb")
            if data is None:
                raise FileNotFoundError(f"No discounted_linucb state in {target}")
            return cls.from_dict(data)
        with _file_lock(target):
            data = json.loads(target.read_text(encoding="utf-8"))
        return cls.from_dict(data)

    def locked_update(
        self,
        path: str | Path,
        arm_id: str,
        x: Sequence[float],
        reward: float,
    ) -> None:
        """Atomically load, update, and persist bandit state under a cross-process lock."""
        target = Path(path)
        with _file_lock(target):
            if target.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
                data = _sqlite_read_state(target, "discounted_linucb")
                if data is not None:
                    loaded = self.from_dict(data)
                    self.dim = loaded.dim
                    self.alpha = loaded.alpha
                    self.l2_reg = loaded.l2_reg
                    self.gamma = loaded.gamma
                    self._A = loaded._A
                    self._b = loaded._b
                    self._A_inv = loaded._A_inv
                    self._theta = loaded._theta
                self.update(arm_id, x, reward)
                _sqlite_write_state(target, "discounted_linucb", self.to_dict())
            else:
                if target.is_file():
                    data = json.loads(target.read_text(encoding="utf-8"))
                    loaded = self.from_dict(data)
                    self.dim = loaded.dim
                    self.alpha = loaded.alpha
                    self.l2_reg = loaded.l2_reg
                    self.gamma = loaded.gamma
                    self._A = loaded._A
                    self._b = loaded._b
                    self._A_inv = loaded._A_inv
                    self._theta = loaded._theta
                self.update(arm_id, x, reward)
                _atomic_write_json(target, self.to_dict())


class LagrangianBudgetDual:
    """Dynamic Lagrangian dual variable with P0 risk-floor protection."""

    def __init__(
        self,
        total_budget: float,
        remaining_budget: float | None = None,
        lambda_init: float = 0.0,
        lr: float = 0.1,
        max_lambda: float = 10.0,
        p0_risk_threshold: float = 0.75,
    ) -> None:
        self.total_budget = max(1e-9, float(total_budget))
        self.remaining_budget = (
            self.total_budget
            if remaining_budget is None
            else max(0.0, float(remaining_budget))
        )
        self.lambda_dual = max(0.0, min(float(max_lambda), float(lambda_init)))
        self.lr = float(lr)
        self.max_lambda = float(max_lambda)
        self.p0_risk_threshold = float(p0_risk_threshold)

    def effective_lambda(self, risk: float = 0.0) -> float:
        """Return effective cost penalty, protecting P0 high-risk tasks from starvation."""
        if float(risk) >= self.p0_risk_threshold:
            return 0.0
        used_ratio = 1.0 - (self.remaining_budget / self.total_budget)
        used_ratio = max(0.0, min(1.0, used_ratio))
        dynamic = self.lambda_dual + used_ratio * (self.max_lambda * 0.25)
        return max(0.0, min(self.max_lambda, dynamic))

    def update_dual(self, cost_spent: float, target_cost: float | None = None) -> float:
        """Dual ascent step on budget constraint."""
        target = (self.total_budget * 0.05) if target_cost is None else float(target_cost)
        grad = float(cost_spent) - target
        self.lambda_dual = max(0.0, min(self.max_lambda, self.lambda_dual + self.lr * grad))
        return self.lambda_dual

    @property
    def total_budget_usd(self) -> float:
        return self.total_budget

    @property
    def spent_usd(self) -> float:
        return max(0.0, self.total_budget - self.remaining_budget)

    def record_spend(self, cost_units: float) -> float:
        """Record actual spend and update remaining budget + dual."""
        spent = max(0.0, float(cost_units))
        self.remaining_budget = max(0.0, self.remaining_budget - spent)
        return self.update_dual(spent)

    def record_spend_usd(self, actual_usd: float) -> float:
        """Record actual spend in USD and update remaining budget + dual."""
        return self.record_spend(actual_usd)

    def record_commit_receipt(self, receipt: Any) -> float:
        """Consume actual_usd from a CommitReceipt object or mapping and update dual."""
        if hasattr(receipt, "actual_usd"):
            raw = getattr(receipt, "actual_usd")
        elif isinstance(receipt, Mapping) and "actual_usd" in receipt:
            raw = receipt["actual_usd"]
        else:
            raise ValueError("receipt must provide an 'actual_usd' attribute or key")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError(f"receipt.actual_usd must be a finite number, got {raw!r}")
        actual = float(raw)
        if not math.isfinite(actual) or actual < 0.0:
            raise ValueError(f"receipt.actual_usd must be finite and >= 0, got {actual!r}")
        return self.record_spend_usd(actual)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_budget": self.total_budget,
            "remaining_budget": self.remaining_budget,
            "lambda_dual": self.lambda_dual,
            "lr": self.lr,
            "max_lambda": self.max_lambda,
            "p0_risk_threshold": self.p0_risk_threshold,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LagrangianBudgetDual:
        return cls(
            total_budget=float(data["total_budget"]),
            remaining_budget=float(data["remaining_budget"]),
            lambda_init=float(data["lambda_dual"]),
            lr=float(data.get("lr", 0.1)),
            max_lambda=float(data.get("max_lambda", 10.0)),
            p0_risk_threshold=float(data.get("p0_risk_threshold", 0.75)),
        )


@dataclass(frozen=True)
class RoutingDecision:
    """Result of a single routing decision."""

    arm_id: str
    harness: HarnessKind
    model_or_tool: str
    ucb_score: float
    lagrangian_utility: float
    expected_cost: float
    lambda_dual: float
    shadow_mode: bool
    fallback_reason: str | None
    context_vector: tuple[float, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "harness": self.harness.value,
            "model_or_tool": self.model_or_tool,
            "ucb_score": float(self.ucb_score),
            "lagrangian_utility": float(self.lagrangian_utility),
            "expected_cost": float(self.expected_cost),
            "lambda_dual": float(self.lambda_dual),
            "shadow_mode": bool(self.shadow_mode),
            "fallback_reason": self.fallback_reason,
            "context_vector": list(self.context_vector),
        }


@dataclass(frozen=True)
class PromotionDecision:
    """Result of evaluating a candidate routing policy via DR-OPE."""

    promoted: bool
    ope_result: OPEResult
    reason: str


class PromotionGate:
    """Fail-closed DR-OPE promotion gate for shadow -> active routing."""

    def evaluate_candidate(
        self,
        traces: Sequence[Mapping[str, Any]],
        candidate_policy: Callable[[Mapping[str, Any]], str],
        baseline_value: float = 0.0,
        min_ess: float = 20.0,
    ) -> PromotionDecision:
        try:
            from fractalpus.causal_replay import evaluate_routing_policy_dr_ope
        except ImportError as exc:
            return PromotionDecision(
                promoted=False,
                ope_result=OPEResult(verdict="REJECTED"),
                reason=f"causal_replay.evaluate_routing_policy_dr_ope unavailable: {exc}",
            )

        ope_result = evaluate_routing_policy_dr_ope(
            traces=traces,
            target_policy=candidate_policy,
            baseline_value=baseline_value,
            min_ess=min_ess,
        )
        if ope_result.verdict != "CONFIRMED":
            return PromotionDecision(
                promoted=False,
                ope_result=ope_result,
                reason=f"OPE verdict is {ope_result.verdict}, expected CONFIRMED",
            )
        if ope_result.ci_low <= baseline_value:
            return PromotionDecision(
                promoted=False,
                ope_result=ope_result,
                reason=(
                    f"OPE lower CI ({ope_result.ci_low:.4f}) <= baseline ({baseline_value:.4f})"
                ),
            )
        if ope_result.ess < min_ess:
            return PromotionDecision(
                promoted=False,
                ope_result=ope_result,
                reason=(
                    f"OPE ESS ({ope_result.ess:.2f}) < min_ess ({min_ess:.2f})"
                ),
            )
        return PromotionDecision(
            promoted=True,
            ope_result=ope_result,
            reason="CONFIRMED with ci_low > baseline_value and sufficient ESS",
        )


def _extract_context(task: Any, dim: int = 7) -> tuple[tuple[float, ...], float]:
    """Extract 7-dim context vector and risk score from task."""
    global LAST_CONTEXT_FALLBACK_REASON, CONTEXT_FALLBACK_COUNT
    if isinstance(task, (list, tuple)) and len(task) == dim:
        vec = tuple(float(v) for v in task)
        risk = max(0.0, min(1.0, vec[0]))
        return vec, risk

    try:
        from fractalpus.jev_features import extract_routing_context_vector

        vec_raw = extract_routing_context_vector(task)
        vec = tuple(float(v) for v in vec_raw[:dim])
        if len(vec) < dim:
            vec = vec + (0.0,) * (dim - len(vec))
        risk = float(task.get("risk", vec[0])) if isinstance(task, Mapping) else float(vec[0])
        return vec, max(0.0, min(1.0, risk))
    except Exception as exc:
        CONTEXT_FALLBACK_COUNT += 1
        LAST_CONTEXT_FALLBACK_REASON = f"{type(exc).__name__}: {exc}"
        logger.warning(
            "jev_features.extract_routing_context_vector failed; using fallback context: %s",
            LAST_CONTEXT_FALLBACK_REASON,
        )

    if isinstance(task, Mapping):
        risk = float(task.get("risk", 0.5))
        complexity = float(task.get("complexity", 0.5))
        size_norm = float(task.get("size_norm", 0.5))
        has_tests = 1.0 if task.get("has_tests", False) else 0.0
        is_security = 1.0 if task.get("is_security", False) else 0.0
        urgency = float(task.get("urgency", 0.5))
        vec = (
            max(0.0, min(1.0, risk)),
            max(0.0, min(1.0, complexity)),
            max(0.0, min(1.0, size_norm)),
            has_tests,
            is_security,
            max(0.0, min(1.0, urgency)),
            1.0,
        )
        return vec, max(0.0, min(1.0, risk))

    return (0.5, 0.5, 0.5, 0.0, 0.0, 0.5, 1.0), 0.5


class RoutingEconomy:
    """Top-level Routing Economy coordinator."""

    def __init__(
        self,
        arms: Sequence[ArmSpec] | None = None,
        total_budget: float = 100.0,
        mode: str = "active",
        state_path: str | Path | None = None,
        banned_substrings: Sequence[str] | None = None,
    ) -> None:
        self.arms: tuple[ArmSpec, ...] = tuple(arms) if arms is not None else DEFAULT_ARMS
        self.mode = str(mode)
        self.state_path = Path(state_path) if state_path is not None else None
        self.banned_substrings = list(banned_substrings) if banned_substrings is not None else None
        self._banned_cache: dict[bool, list[str]] = {}
        self._allow_overrides_cache: dict[bool, list[str]] = {}
        self.bandit = DiscountedLinUCB(dim=7, arms=self.arms)
        self.dual = LagrangianBudgetDual(total_budget=total_budget)
        self.promotion_gate = PromotionGate()
        if self.state_path is not None and self.state_path.is_file():
            self.load(self.state_path)

    def select_arm(
        self,
        task: Any,
        *,
        astra_passes_used: int = 0,
        is_child: bool = True,
        max_astra_audits_per_pr: int = 1,
    ) -> RoutingDecision:
        """Select the optimal allowed arm under Lagrangian budget dual."""
        ctx, risk = _extract_context(task, dim=self.bandit.dim)
        if self.banned_substrings is not None:
            banned = self.banned_substrings
            allow_ov: list[str] | None = None
        else:
            if is_child not in self._banned_cache:
                b_list, a_list = _load_banned_policy_from_config(is_child=is_child)
                self._banned_cache[is_child] = b_list
                self._allow_overrides_cache[is_child] = a_list
            banned = self._banned_cache[is_child]
            allow_ov = self._allow_overrides_cache[is_child]
        allowed = filter_allowed_arms(
            self.arms,
            banned,
            is_child=is_child,
            max_astra_audits_per_pr=max_astra_audits_per_pr,
            astra_passes_used=astra_passes_used,
            allow_overrides=allow_ov,
        )
        if risk >= self.dual.p0_risk_threshold:
            risk_eligible = [
                a for a in allowed
                if a.harness != HarnessKind.LOCAL_JEV
                and a.min_risk_floor <= risk <= a.max_risk_ceiling
            ]
            if risk_eligible:
                allowed = risk_eligible
        lam = self.dual.effective_lambda(risk=risk)
        shadow = str(self.mode).strip().lower() in {"shadow", "off"}

        if not allowed:
            return RoutingDecision(
                arm_id="",
                harness=HarnessKind.LOCAL_JEV,
                model_or_tool="",
                ucb_score=0.0,
                lagrangian_utility=0.0,
                expected_cost=0.0,
                lambda_dual=lam,
                shadow_mode=shadow,
                fallback_reason="no_allowed_arms_fail_closed",
                context_vector=ctx,
            )

        best_arm = allowed[0]
        best_ucb = -math.inf
        best_util = -math.inf
        for arm in allowed:
            ucb = self.bandit.score_arm(arm.arm_id, ctx)
            util = ucb - lam * arm.cost_units
            if util > best_util:
                best_util = util
                best_ucb = ucb
                best_arm = arm

        return RoutingDecision(
            arm_id=best_arm.arm_id,
            harness=best_arm.harness,
            model_or_tool=best_arm.model_or_tool,
            ucb_score=best_ucb,
            lagrangian_utility=best_util,
            expected_cost=best_arm.cost_units,
            lambda_dual=lam,
            shadow_mode=shadow,
            fallback_reason=None,
            context_vector=ctx,
        )

    def record_outcome(
        self,
        task: Any,
        arm_id: str,
        quality: float,
        cost_units: float | None = None,
        *,
        actual_usd: float | None = None,
        propensity: float = 1.0,
    ) -> None:
        """Update bandit and Lagrangian dual with observed outcome."""
        del propensity  # Reserved for logged IPS/DR-OPE trace consumers.
        ctx, _ = _extract_context(task, dim=self.bandit.dim)
        self.bandit.update(arm_id, ctx, float(quality))
        spend = (
            actual_usd
            if actual_usd is not None
            else (cost_units if cost_units is not None else 0.0)
        )
        self.dual.record_spend_usd(float(spend))

    @staticmethod
    def _read_jsonl_resilient(path: Path) -> tuple[list[dict[str, Any]], int]:
        if not path.is_file():
            return [], 0
        records: list[dict[str, Any]] = []
        malformed = 0
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            return [], 1
        for raw_line in text.splitlines():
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
            records.append(parsed)
        return records, malformed

    @staticmethod
    def _coerce_finite_float(val: Any) -> float | None:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        f = float(val)
        return f if math.isfinite(f) else None

    @classmethod
    def _extract_outcome_reward(cls, rec: Mapping[str, Any]) -> float | None:
        for key in ("reward_scalar", "reward", "quality", "score", "outcome_score"):
            if key in rec:
                val = cls._coerce_finite_float(rec[key])
                if val is not None:
                    return val
        outcome = rec.get("outcome")
        if isinstance(outcome, str):
            low = outcome.strip().lower()
            if low in {"success", "pass", "passed", "merged", "confirmed", "ok"}:
                return 1.0
            if low in {"partial", "mixed"}:
                return 0.5
            if low in {"fail", "failed", "failure", "error", "rejected", "rolled_back"}:
                return 0.0
        for bkey in (
            "pass_first_try",
            "verified_pass",
            "ci_passed",
            "first_pass_merge",
            "independent_verifier_passed",
            "merged",
            "first_pass_ci",
            "success",
            "passed",
        ):
            if isinstance(rec.get(bkey), bool):
                val = 1.0 if rec[bkey] else 0.0
                if rec.get("rolled_back") is True:
                    val = 0.0
                return val
        status = rec.get("status")
        if isinstance(status, str):
            st_low = status.strip().lower()
            if st_low in {"completed", "complete", "passed", "success", "done", "merged", "verified"}:
                return 0.0 if rec.get("rolled_back") is True else 1.0
            if st_low in {"failed", "error", "aborted", "rejected"}:
                return 0.0
        if rec.get("rolled_back") is True:
            return 0.0
        return None

    @classmethod
    def _extract_spend(cls, rec: Mapping[str, Any]) -> float | None:
        for key in ("actual_usd", "token_cost_usd", "cost_usd", "cost_units"):
            if key in rec:
                val = cls._coerce_finite_float(rec[key])
                if val is not None and val > 0.0:
                    return val
        return None

    @staticmethod
    def _extract_arm_id(rec: Mapping[str, Any]) -> str | None:
        for key in (
            "arm_id",
            "selected_arm",
            "model_or_tool",
            "model",
            "model_tier",
            "tier",
            "role_id",
            "role",
            "level",
        ):
            val = rec.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        selected = rec.get("selected")
        if isinstance(selected, Mapping):
            for key in (
                "arm_id",
                "model_or_tool",
                "model",
                "model_tier",
                "tier",
                "role_id",
                "role",
                "level",
            ):
                val = selected.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return None

    def _ingest_records(
        self,
        records: Sequence[Mapping[str, Any]],
        arms_updated: set[str],
    ) -> tuple[int, int]:
        ingested = 0
        skipped = 0
        for rec in records:
            reward = self._extract_outcome_reward(rec)
            if reward is None:
                skipped += 1
                continue
            arm_id = self._extract_arm_id(rec)
            if not arm_id:
                skipped += 1
                continue
            raw_ctx = rec.get("context_vector")
            if isinstance(raw_ctx, (list, tuple)) and len(raw_ctx) == self.bandit.dim:
                coerced = [self._coerce_finite_float(v) for v in raw_ctx]
                if all(v is not None for v in coerced):
                    ctx = tuple(v for v in coerced if v is not None)
                else:
                    ctx, _ = _extract_context(rec, dim=self.bandit.dim)
            else:
                ctx, _ = _extract_context(rec, dim=self.bandit.dim)
            self.bandit.update(arm_id, ctx, reward)
            spend = self._extract_spend(rec)
            if spend is not None:
                self.dual.record_spend_usd(spend)
            arms_updated.add(arm_id)
            ingested += 1
        return ingested, skipped

    def ingest_ledger_and_outcomes(
        self,
        routing_ledger_path: str | Path,
        role_outcomes_path: str | Path | None = None,
    ) -> dict[str, Any]:
        """Resiliently ingest outcome records from routing ledger and optional role outcomes JSONL."""
        arms_updated: set[str] = set()
        rl_records, rl_malformed = self._read_jsonl_resilient(Path(routing_ledger_path))
        rl_ingested, rl_skipped = self._ingest_records(rl_records, arms_updated)

        ro_ingested = 0
        ro_skipped = 0
        ro_malformed = 0
        if role_outcomes_path is not None:
            ro_records, ro_malformed = self._read_jsonl_resilient(Path(role_outcomes_path))
            ro_ingested, ro_skipped = self._ingest_records(ro_records, arms_updated)

        return {
            "routing_ledger_ingested": rl_ingested,
            "role_outcomes_ingested": ro_ingested,
            "total_ingested": rl_ingested + ro_ingested,
            "malformed_lines": rl_malformed + ro_malformed,
            "skipped_records": rl_skipped + ro_skipped,
            "arms_updated": sorted(arms_updated),
        }

    def rank_role_overlay_tier(
        self,
        task: Any,
        candidates: Sequence[Mapping[str, Any]],
        *,
        bandit: Any = None,
        is_child: bool = True,
        model_tiers: Sequence[str] | None = None,
        algorithm: str = "hybrid",
        config: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Rank (role, overlay_ids, model_tier) candidates via LinUCB + Dual + SpecializationBandit."""
        merged_cfg = _load_merged_config(config)
        banned, allow_ov = _load_banned_policy_from_config(is_child=is_child, config=merged_cfg)
        models_raw = merged_cfg.get("models")
        models_cfg = models_raw if isinstance(models_raw, Mapping) else {}

        def _is_banned_value(raw_val: str) -> bool:
            low = raw_val.strip().lower()
            if not low:
                return False
            if any(ov == low or ov in low for ov in allow_ov):
                return False
            return any(sub in low for sub in banned)

        spec_bandit = bandit
        if spec_bandit is None:
            try:
                from fractalpus.specialization_selector import ContextualSpecializationBandit

                spec_bandit = ContextualSpecializationBandit(
                    config=merged_cfg,
                    is_child=is_child,
                )
            except (ImportError, AttributeError, TypeError, ValueError):
                spec_bandit = None

        ctx, risk = _extract_context(task, dim=self.bandit.dim)
        lam = self.dual.effective_lambda(risk=risk)
        algo = str(algorithm or "hybrid").strip().lower()
        arm_by_id: dict[str, ArmSpec] = {a.arm_id.lower(): a for a in self.arms}
        arm_by_model: dict[str, ArmSpec] = {a.model_or_tool.lower(): a for a in self.arms}
        default_tiers = tuple(str(t) for t in model_tiers) if model_tiers is not None else ("worker", "l3", "l2")

        ranked: list[dict[str, Any]] = []
        for cand in candidates:
            if not isinstance(cand, Mapping):
                continue
            role = str(cand.get("role", "")).strip()
            raw_overlays = cand.get("overlay_ids", ())
            if isinstance(raw_overlays, str):
                overlay_ids = (raw_overlays,) if raw_overlays.strip() else ()
            elif isinstance(raw_overlays, (list, tuple)):
                overlay_ids = tuple(str(o) for o in raw_overlays if str(o).strip())
            else:
                overlay_ids = ()
            task_family = str(cand.get("task_family", "*") or "*")
            fit_score = self._coerce_finite_float(cand.get("fit_score", 0.5))
            if fit_score is None:
                fit_score = 0.5

            if model_tiers is not None:
                cand_tiers = default_tiers
            elif isinstance(cand.get("model_tier"), str) and str(cand["model_tier"]).strip():
                cand_tiers = (str(cand["model_tier"]).strip(),)
            else:
                cand_tiers = default_tiers

            for tier in cand_tiers:
                tier_key = tier.strip().lower()
                raw_resolved = (
                    cand.get("resolved_model")
                    or cand.get("model")
                    or models_cfg.get(tier_key)
                    or ""
                )
                resolved_model = str(raw_resolved).strip()
                if _is_banned_value(tier_key) or _is_banned_value(resolved_model):
                    continue

                matched_arm = (
                    arm_by_model.get(resolved_model.lower())
                    or arm_by_id.get(_slugify_arm_id(resolved_model))
                    or arm_by_id.get(tier_key)
                )
                if matched_arm is not None:
                    arm_id = matched_arm.arm_id
                    arm_cost = float(matched_arm.cost_units)
                else:
                    arm_id = _slugify_arm_id(resolved_model or tier_key)
                    tier_def = _TIER_DEFAULTS.get(tier_key)
                    arm_cost = (
                        0.0
                        if (resolved_model.lower() == "local_jev_rule" or arm_id == "local_jev_rule")
                        else float(tier_def["cost_units"]) if tier_def is not None else 0.5
                    )
                if _is_banned_value(arm_id):
                    continue

                if algo == "thompson":
                    linucb_score = self.bandit.sample_arm(arm_id, ctx, scale=0.25)
                elif algo == "ucb":
                    linucb_score = self.bandit.score_arm(arm_id, ctx)
                else:
                    seed_val = int(
                        hashlib.sha256(f"{role}:{arm_id}:{algo}".encode("utf-8")).hexdigest()[:8],
                        16,
                    )
                    linucb_score = 0.5 * self.bandit.score_arm(arm_id, ctx) + 0.5 * (
                        self.bandit.sample_arm(arm_id, ctx, rng=random.Random(seed_val), scale=0.15)
                    )

                spec_score: float | None = None
                spec_cost_prov = ""
                if spec_bandit is not None and hasattr(spec_bandit, "score_combo"):
                    try:
                        scored = spec_bandit.score_combo(
                            role,
                            overlay_ids=overlay_ids,
                            model_tier=tier_key,
                            task_family=task_family,
                            fit_score=fit_score,
                            resolved_model=resolved_model,
                            algorithm=algo,
                            is_child=is_child,
                            config=merged_cfg,
                        )
                        if getattr(scored, "eligible", True) is False:
                            continue
                        raw_sc = getattr(scored, "score", None)
                        spec_score = self._coerce_finite_float(raw_sc)
                        spec_cost_prov = str(getattr(scored, "cost_provenance", "") or "")
                    except (TypeError, ValueError, AttributeError):
                        spec_score = None

                raw_cand_cost = self._coerce_finite_float(
                    cand.get("expected_cost_usd", cand.get("actual_usd"))
                )
                expected_cost = max(0.0, raw_cand_cost) if raw_cand_cost is not None else max(0.0, arm_cost)
                is_det_rule = (
                    arm_id == "local_jev_rule"
                    or resolved_model.lower() == "local_jev_rule"
                )
                is_hosted_jev = (
                    resolved_model.lower() == JEV_HOSTED_MODEL_ID
                    or resolved_model.lower().startswith("jev-")
                )
                has_receipt = (
                    bool(cand.get("receipt_id"))
                    or self._coerce_finite_float(cand.get("actual_usd")) is not None
                    or str(cand.get("cost_provenance", "")).strip() == "hosted_api_receipt"
                    or spec_cost_prov == "hosted_api_receipt"
                    or is_hosted_jev
                )
                if is_det_rule:
                    cost_provenance = "deterministic_rule"
                elif has_receipt:
                    cost_provenance = "hosted_api_receipt"
                else:
                    cost_provenance = "unmeasured"

                if spec_score is not None:
                    joint_utility = 0.5 * linucb_score + 0.5 * spec_score - lam * expected_cost
                else:
                    joint_utility = linucb_score + 0.25 * fit_score - lam * expected_cost

                ranked.append(
                    {
                        "role": role,
                        "overlay_ids": list(overlay_ids),
                        "model_tier": tier_key,
                        "resolved_model": resolved_model,
                        "arm_id": arm_id,
                        "task_family": task_family,
                        "linucb_score": float(linucb_score),
                        "specialization_score": float(spec_score) if spec_score is not None else None,
                        "expected_cost": float(expected_cost),
                        "lambda_dual": float(lam),
                        "joint_utility": float(joint_utility),
                        "cost_provenance": cost_provenance,
                        "algorithm": algo,
                    }
                )

        ranked.sort(
            key=lambda item: (
                -item["joint_utility"],
                item["expected_cost"],
                item["role"],
                item["model_tier"],
                item["arm_id"],
            )
        )
        return ranked

    def try_promote_shadow(
        self,
        traces: Sequence[Mapping[str, Any]],
        candidate_policy: Callable[[Mapping[str, Any]], str],
        *,
        baseline_value: float = 0.0,
        min_ess: float = 20.0,
    ) -> PromotionDecision:
        """Evaluate candidate policy via DR-OPE and promote from shadow to active if confirmed."""
        decision = self.promotion_gate.evaluate_candidate(
            traces=traces,
            candidate_policy=candidate_policy,
            baseline_value=baseline_value,
            min_ess=min_ess,
        )
        if decision.promoted:
            self.mode = "active"
            if self.state_path is not None:
                self.save(self.state_path)
        return decision

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "arms": [arm.to_dict() for arm in self.arms],
            "bandit": self.bandit.to_dict(),
            "dual": self.dual.to_dict(),
        }

    def save(self, path: str | Path) -> None:
        target = Path(path)
        payload = self.to_dict()
        if target.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
            _sqlite_write_state(target, "routing_economy", payload)
        else:
            with _file_lock(target):
                _atomic_write_json(target, payload)

    def load(self, path: str | Path) -> None:
        target = Path(path)
        if target.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
            data = _sqlite_read_state(target, "routing_economy")
            if data is None:
                raise FileNotFoundError(f"No routing_economy state in {target}")
        else:
            with _file_lock(target):
                data = json.loads(target.read_text(encoding="utf-8"))
        self.mode = str(data.get("mode", self.mode))
        if "arms" in data and isinstance(data["arms"], list):
            self.arms = tuple(ArmSpec.from_dict(a) for a in data["arms"])
        if "bandit" in data and isinstance(data["bandit"], Mapping):
            self.bandit = DiscountedLinUCB.from_dict(data["bandit"])
        if "dual" in data and isinstance(data["dual"], Mapping):
            self.dual = LagrangianBudgetDual.from_dict(data["dual"])


@dataclass(frozen=True)
class RoutingDecisionReceiptV1:
    """Frozen schema receipt for a routing decision (arch_collective_iq.md §4.1)."""

    schema_version: str = "1.0"
    receipt_id: str = ""
    policy_version: str = ""
    policy_mode: str = "active"
    conversation_id: str = ""
    budget_reservation_id: str = ""
    input_features: dict[str, Any] = field(default_factory=dict)
    active_gear: str = "cruise"
    jev_signals: dict[str, Any] = field(default_factory=dict)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    selected: dict[str, Any] = field(default_factory=dict)
    reason_codes: list[str] = field(default_factory=list)
    peer_sniper_enabled: bool = False

    def __post_init__(self) -> None:
        if not self.peer_sniper_enabled:
            sel = dict(self.selected) if isinstance(self.selected, Mapping) else {}
            sel.setdefault("external_peer_sniper", False)
            object.__setattr__(self, "selected", sel)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "policy_version": self.policy_version,
            "policy_mode": self.policy_mode,
            "conversation_id": self.conversation_id,
            "budget_reservation_id": self.budget_reservation_id,
            "input_features": dict(self.input_features),
            "active_gear": self.active_gear,
            "jev_signals": dict(self.jev_signals),
            "candidates": [dict(c) for c in self.candidates],
            "selected": dict(self.selected),
            "reason_codes": list(self.reason_codes),
            "peer_sniper_enabled": bool(self.peer_sniper_enabled),
        }

    def content_sha256(self) -> str:
        return _sha256_canonical(self.to_dict())


@dataclass(frozen=True)
class TierOutcomeLedgerEntryV1:
    """Frozen schema entry for a routing tier outcome (arch_collective_iq.md §4.1)."""

    schema_version: str = "1.0"
    entry_id: str = ""
    receipt_id: str = ""
    conversation_id: str = ""
    budget_reservation_id: str = ""
    pr_number: int | None = None
    commit_sha: str = ""
    policy_version: str = ""
    active_gear: str = "cruise"
    model: str = ""
    level: str = ""
    role: str = ""
    risk_tier: str = "R1"
    modality: str = "cli_api"
    first_pass_ci: bool = False
    rework_rounds: int = 0
    merged: bool = False
    rolled_back: bool = False
    colmad_passed: bool = False
    holdout_passed: bool = False
    token_estimate: int = 0
    wall_seconds: float = 0.0
    actual_usd: float = 0.0
    cost_per_merged_pr_usd: float = 0.0
    context_vector: tuple[float, ...] = ()
    reward_scalar: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "entry_id": self.entry_id,
            "receipt_id": self.receipt_id,
            "conversation_id": self.conversation_id,
            "budget_reservation_id": self.budget_reservation_id,
            "pr_number": self.pr_number,
            "commit_sha": self.commit_sha,
            "policy_version": self.policy_version,
            "active_gear": self.active_gear,
            "model": self.model,
            "level": self.level,
            "role": self.role,
            "risk_tier": self.risk_tier,
            "modality": self.modality,
            "first_pass_ci": bool(self.first_pass_ci),
            "rework_rounds": int(self.rework_rounds),
            "merged": bool(self.merged),
            "rolled_back": bool(self.rolled_back),
            "colmad_passed": bool(self.colmad_passed),
            "holdout_passed": bool(self.holdout_passed),
            "token_estimate": int(self.token_estimate),
            "wall_seconds": float(self.wall_seconds),
            "actual_usd": float(self.actual_usd),
            "cost_per_merged_pr_usd": float(self.cost_per_merged_pr_usd),
            "context_vector": [float(v) for v in self.context_vector],
            "reward_scalar": float(self.reward_scalar),
        }

    def content_sha256(self) -> str:
        return _sha256_canonical(self.to_dict())


def emit_routing_decision_receipt(
    path: str | Path,
    receipt: RoutingDecisionReceiptV1,
) -> dict[str, Any]:
    """Append a RoutingDecisionReceiptV1 as a canonical JSONL line under a cross-process lock."""
    payload = receipt.to_dict()
    _locked_append_jsonl(Path(path), payload)
    return payload


def _backfill_model_from_ops(ledger_path: Path, conversation_id: str) -> str:
    """Backfill an empty model field from real recorded metadata adjacent to ledger_path.

    Checks shift cards under ``shifts/`` and adjacent ``routing_decisions.jsonl``.
    Never invents model names; returns ``""`` if no recorded metadata is found.
    """
    cid = str(conversation_id or "").strip()
    if not cid:
        return ""
    parent = ledger_path.parent
    candidate_ops_dirs = [parent]
    if parent.name in ("routing", "economy", "ledger", "telemetry") and parent.parent != parent:
        candidate_ops_dirs.append(parent.parent)
    for ops_dir in candidate_ops_dirs:
        shifts_dir = ops_dir / "shifts"
        if shifts_dir.is_dir():
            direct = shifts_dir / f"{cid}.json"
            cards = [direct] if direct.is_file() else sorted(shifts_dir.glob("*.json"))
            for card_path in cards:
                try:
                    data = json.loads(card_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(data, dict):
                    continue
                card_cid = str(data.get("conversation_id") or "").strip()
                if card_path != direct and card_cid != cid:
                    continue
                for key in ("model", "effective_model_arg", "requested_model"):
                    val = str(data.get(key) or "").strip()
                    if val:
                        return val
        rd_path = ops_dir / "routing_decisions.jsonl"
        if rd_path.is_file():
            try:
                lines = rd_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                if str(rec.get("conversation_id") or "").strip() != cid:
                    continue
                sel = rec.get("selected")
                if isinstance(sel, dict):
                    val = str(sel.get("model") or "").strip()
                    if val:
                        return val
                val = str(rec.get("model") or "").strip()
                if val:
                    return val
    return ""


def emit_tier_outcome_entry(
    path: str | Path,
    entry: TierOutcomeLedgerEntryV1,
) -> dict[str, Any]:
    """Append a TierOutcomeLedgerEntryV1 as a canonical JSONL line under a cross-process lock."""
    target = Path(path)
    payload = entry.to_dict()
    if not str(payload.get("model") or "").strip() and str(payload.get("conversation_id") or "").strip():
        backfilled = _backfill_model_from_ops(target, str(payload["conversation_id"]))
        if backfilled:
            payload["model"] = backfilled
    _locked_append_jsonl(target, payload)
    return payload
