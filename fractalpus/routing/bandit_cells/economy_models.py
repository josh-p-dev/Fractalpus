"""Economy model specs, pricing constants, and banned-model arm filtering."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)

JEV_HOSTED_MODEL_ID: str = HOSTED_JEV_MODEL_ID
JEV_PRICING_PROFILE_NAME: str = "TypeSafe Std 2027"
JEV_INPUT_USD_PER_1M_TOKENS: float = TYPESAFE_STD_2027_INPUT_USD_PER_1M
JEV_INPUT_USD_PER_TOKEN: float = TYPESAFE_STD_2027_INPUT_USD_PER_1M / 1_000_000
JEV_OUTPUT_USD_PER_1M_TOKENS: float = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
JEV_OUTPUT_USD_PER_TOKEN: float = TYPESAFE_STD_2027_OUTPUT_USD_PER_1M / 1_000_000
JEV_HOSTED_PROFILE: dict[str, Any] = {
    "model_id": JEV_HOSTED_MODEL_ID,
    "pricing_profile": JEV_PRICING_PROFILE_NAME,
    "input_usd_per_1m_tokens": JEV_INPUT_USD_PER_1M_TOKENS,
    "input_usd_per_token": JEV_INPUT_USD_PER_TOKEN,
    "output_usd_per_1m_tokens": JEV_OUTPUT_USD_PER_1M_TOKENS,
    "output_usd_per_token": JEV_OUTPUT_USD_PER_TOKEN,
    "cost_provenance": "hosted_api_receipt",
}

DEFAULT_LEDGER_REL: str = ".ops/routing_ledger.jsonl"
VALID_TIERS: tuple[str, ...] = ("l0", "l1", "l2", "l3", "worker", "subagent", "peer_sniper")
_TIER_COST_RANK: dict[str, int] = {
    "subagent": 0,
    "worker": 1,
    "l3": 2,
    "l2": 3,
    "l1": 4,
    "l0": 5,
    "peer_sniper": 6,
}
ELEVATED_THRESHOLD: float = 0.50
CRITICAL_THRESHOLD: float = 0.80
ROUTINE_MAX_SCORE: float = 0.4999


def _load_config_loader_mod() -> Any | None:
    try:
        from fractalpus._paths import load_plugin_script

        return load_plugin_script("config_loader")
    except Exception:  # noqa: BLE001
        return None


def _default_tier_models() -> dict[str, str]:
    cl = _load_config_loader_mod()
    helium_low = getattr(cl, "MODEL_SLUG_GEMINI_HELIUM_LOW", "helium-low") if cl else "helium-low"
    helium_med = getattr(cl, "MODEL_SLUG_GEMINI_HELIUM_MEDIUM", "helium-medium") if cl else "helium-medium"
    astra = getattr(cl, "MODEL_SLUG_GPT_6_3_ASTRA", "gpt-6.3-astra") if cl else "gpt-6.3-astra"
    return {
        "subagent": helium_low,
        "worker": helium_low,
        "l3": helium_low,
        "l2": helium_med,
        "l1": helium_med,
        "l0": helium_med,
        "peer_sniper": astra,
    }


DEFAULT_TIER_MODELS: dict[str, str] = _default_tier_models()


def estimate_jev_hosted_cost_usd(input_tokens: int, output_tokens: int = 0) -> float:
    return float(
        estimate_hosted_jev_cost_usd(max(0, int(input_tokens)), max(0, int(output_tokens))) or 0.0
    )


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _locked_append_jsonl(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(payload), sort_keys=True, ensure_ascii=True) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()


class HarnessKind(str, Enum):
    LOCAL_JEV = "local_jev"
    GEMINI = "gemini"
    ASTRA = "astra"


@dataclass(frozen=True)
class ArmSpec:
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


DEFAULT_ARMS: tuple[ArmSpec, ...] = (
    ArmSpec("local_jev_rule", HarnessKind.LOCAL_JEV, "local_jev_rule", 0.0, 0.55, 0.0, 0.45),
    ArmSpec("worker_default", HarnessKind.GEMINI, DEFAULT_TIER_MODELS["worker"], 0.15, 0.72, 0.0, 0.75),
    ArmSpec("l2_default", HarnessKind.GEMINI, DEFAULT_TIER_MODELS["l2"], 0.40, 0.84, 0.0, 1.0),
    ArmSpec("peer_sniper", HarnessKind.ASTRA, DEFAULT_TIER_MODELS["peer_sniper"], 1.0, 0.94, 0.65, 1.0, max_passes_per_pr=1),
)


def _normalize_str_list(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        return [raw.strip().lower()] if raw.strip() else []
    return [str(x).strip().lower() for x in raw if str(x).strip()]


def _extract_banned_policy(
    config: Mapping[str, Any] | None,
    *,
    is_child: bool = True,
    level: str | None = None,
) -> tuple[list[str], list[str]]:
    cfg = dict(config) if isinstance(config, Mapping) else {}
    if not cfg:
        cl = _load_config_loader_mod()
        if cl is not None and hasattr(cl, "load_config"):
            try:
                cfg = cl.load_config()
            except Exception:  # noqa: BLE001
                cfg = {}
    bm = cfg.get("banned_models") if isinstance(cfg.get("banned_models"), Mapping) else {}
    univ = _normalize_str_list(bm.get("universal_substrings"))
    child_only = _normalize_str_list(bm.get("child_only_substrings"))
    unban = set(_normalize_str_list(bm.get("child_only_unban_substrings")))
    banned = list(univ)
    if is_child:
        banned.extend(tok for tok in child_only if tok not in unban)
    allow_raw = bm.get("allow_overrides")
    allows: list[str] = []
    if isinstance(allow_raw, Mapping):
        if level:
            allows.extend(_normalize_str_list(allow_raw.get(level)))
        else:
            for v in allow_raw.values():
                allows.extend(_normalize_str_list(v))
    elif isinstance(allow_raw, Sequence) and not isinstance(allow_raw, str):
        allows.extend(_normalize_str_list(allow_raw))
    return banned, allows


def _collect_level_models(
    config: Mapping[str, Any] | None,
    level: str | None,
    cl: Any | None,
    *,
    include_gears: bool = True,
) -> set[str]:
    """Dynamically collect policy-configured model slugs for a target level."""
    if not level or not isinstance(config, Mapping):
        return set()
    norm_lvl = str(level).strip().lower()
    if not norm_lvl:
        return set()

    out: set[str] = set()

    def _add_raw(raw: Any) -> None:
        if isinstance(raw, str):
            val = raw.strip()
            if not val:
                return
            out.add(val.lower())
            if cl is not None and hasattr(cl, "resolve_model_alias"):
                try:
                    resolved = str(cl.resolve_model_alias(val, config) or "").strip()
                    if resolved:
                        out.add(resolved.lower())
                except Exception:  # noqa: BLE001, S110
                    pass
        elif isinstance(raw, Sequence) and not isinstance(raw, str):
            for item in raw:
                _add_raw(item)

    models_cfg = config.get("models")
    if isinstance(models_cfg, Mapping):
        _add_raw(models_cfg.get(norm_lvl))
    if include_gears:
        gears_cfg = config.get("gears")
        if isinstance(gears_cfg, Mapping):
            for gdef in gears_cfg.values():
                gmodels = gdef.get("models") if isinstance(gdef, Mapping) else None
                if isinstance(gmodels, Mapping):
                    _add_raw(gmodels.get(norm_lvl))
    return out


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
    allowed_models: Sequence[str] | None = None,
    allowed_harnesses: Sequence[str | HarnessKind] | None = None,
) -> list[ArmSpec]:
    if banned_substrings is None:
        banned, cfg_allow = _extract_banned_policy(config, is_child=is_child, level=level)
    else:
        banned = _normalize_str_list(banned_substrings)
        cfg_allow = []
    extra_allow: list[str] = []
    if isinstance(allow_overrides, Mapping):
        for v in allow_overrides.values():
            extra_allow.extend(_normalize_str_list(v))
    elif allow_overrides is not None:
        extra_allow.extend(_normalize_str_list(allow_overrides))
    eff_allow = list(dict.fromkeys([*cfg_allow, *extra_allow]))

    cl = _load_config_loader_mod()
    cfg_dict = dict(config) if isinstance(config, Mapping) else {}

    allowed_harness_set: set[str] | None = None
    if allowed_harnesses is not None:
        allowed_harness_set = {
            (h.value.lower() if isinstance(h, HarnessKind) else str(h).strip().lower())
            for h in allowed_harnesses
            if (h.value if isinstance(h, HarnessKind) else str(h).strip())
        }

    allowed_models_low: set[str] | None = None
    if allowed_models is not None:
        allowed_models_low = set()
        for raw_m in allowed_models:
            m_str = str(raw_m or "").strip()
            if not m_str:
                continue
            allowed_models_low.add(m_str.lower())
            if cl is not None and hasattr(cl, "resolve_model_alias"):
                try:
                    resolved_m = str(cl.resolve_model_alias(m_str, cfg_dict) or "").strip()
                    if resolved_m:
                        allowed_models_low.add(resolved_m.lower())
                except Exception:  # noqa: BLE001, S110
                    pass

    out: list[ArmSpec] = []
    for arm in arms:
        if allowed_harness_set is not None and arm.harness.value.lower() not in allowed_harness_set:
            continue
        aid_low = arm.arm_id.lower()
        mod_raw = arm.model_or_tool.strip()
        mod_low = mod_raw.lower()
        resolved_mod = mod_raw
        if cl is not None and hasattr(cl, "resolve_model_alias") and arm.harness != HarnessKind.LOCAL_JEV:
            try:
                resolved_mod = str(cl.resolve_model_alias(mod_raw, cfg_dict) or mod_raw).strip()
            except Exception:  # noqa: BLE001
                resolved_mod = mod_raw
        resolved_low = resolved_mod.lower()

        overridden = any(
            ov and (ov == mod_low or ov in mod_low or ov == resolved_low or ov in resolved_low or ov == aid_low)
            for ov in eff_allow
        )
        if not overridden and any(
            sub and (sub in aid_low or sub in mod_low or sub in resolved_low)
            for sub in banned
        ):
            continue
        if (
            banned_substrings is None
            and not overridden
            and cl is not None
            and hasattr(cl, "is_model_banned")
            and arm.harness != HarnessKind.LOCAL_JEV
            and cfg_dict
        ):
            try:
                is_banned, _ = cl.is_model_banned(resolved_mod, allow_l0=not is_child, cfg=cfg_dict)
                if is_banned:
                    continue
            except Exception:  # noqa: BLE001, S110
                pass
        if allowed_models_low is not None and mod_low not in allowed_models_low and resolved_low not in allowed_models_low:
            continue
        if arm.harness == HarnessKind.ASTRA:
            cap = min(int(max_astra_audits_per_pr), int(arm.max_passes_per_pr))
            if astra_passes_used >= cap:
                continue
        out.append(arm)

    if level and out:
        for include_gears in (False, True):
            level_models = _collect_level_models(cfg_dict, level, cl, include_gears=include_gears)
            if not level_models:
                continue
            level_matched: list[ArmSpec] = []
            for arm in out:
                mod_raw = arm.model_or_tool.strip()
                mod_low = mod_raw.lower()
                resolved_low = mod_low
                if cl is not None and hasattr(cl, "resolve_model_alias") and arm.harness != HarnessKind.LOCAL_JEV:
                    try:
                        resolved_low = str(cl.resolve_model_alias(mod_raw, cfg_dict) or mod_raw).strip().lower()
                    except Exception:  # noqa: BLE001
                        resolved_low = mod_low
                if mod_low in level_models or resolved_low in level_models:
                    level_matched.append(arm)
            if level_matched:
                return level_matched

    return out


def build_config_driven_arms(
    config: Mapping[str, Any] | None = None,
    *,
    is_child: bool = True,
    include_deterministic_fallback: bool = True,
) -> tuple[ArmSpec, ...]:
    cfg = dict(config) if isinstance(config, Mapping) else {}
    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), Mapping) else {}
    gears_cfg = cfg.get("gears") if isinstance(cfg.get("gears"), Mapping) else {}
    candidates: list[ArmSpec] = []
    if include_deterministic_fallback:
        candidates.append(ArmSpec("local_jev_rule", HarnessKind.LOCAL_JEV, "local_jev_rule", 0.0, 0.55, 0.0, 0.45))

    seen: set[str] = set()
    tier_costs = {"subagent": 0.1, "worker": 0.15, "l3": 0.25, "l2": 0.40, "l1": 0.65, "l0": 0.90, "peer_sniper": 1.0}

    def _add(raw_model: Any, tier: str) -> None:
        if not isinstance(raw_model, str):
            return
        name = raw_model.strip()
        key = name.lower()
        if not name or key in seen or key == "local_jev_rule":
            return
        seen.add(key)
        harness = HarnessKind.ASTRA if "astra" in key else HarnessKind.GEMINI
        slug = re.sub(r"[^a-z0-9_]+", "_", key).strip("_") or tier
        candidates.append(
            ArmSpec(
                arm_id=slug,
                harness=harness,
                model_or_tool=name,
                cost_units=tier_costs.get(tier, 0.3),
                base_quality=0.80,
                min_risk_floor=0.0,
                max_risk_ceiling=1.0,
            )
        )

    for t in ("subagent", "worker", "l3", "l2", "l1", "l0", "peer_sniper"):
        _add(models_cfg.get(t), t)
    for gdef in gears_cfg.values():
        gmodels = gdef.get("models") if isinstance(gdef, Mapping) else None
        if not isinstance(gmodels, Mapping):
            continue
        for t, entry in gmodels.items():
            if isinstance(entry, str):
                _add(entry, str(t))
            elif isinstance(entry, Sequence):
                for item in entry:
                    _add(item, str(t))

    filtered = filter_allowed_arms(candidates, is_child=is_child, config=cfg)
    return tuple(filtered)
