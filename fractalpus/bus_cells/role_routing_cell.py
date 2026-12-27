"""Role routing, default model resolution, DRY role prompts, and sniper scope helpers."""
from __future__ import annotations

import copy
import pathlib
import re
import time
from typing import Any

from ._shared import (
    CHEAP_WORKER_ROLES,
    DEFAULT_SNIPER_MAX_FILES,
    MAX_SNIPER_FILES,
    _PCP_ENGINE_ROLE_FALLBACKS,
    _resolve_tier_model_safe,
    config_loader,
    get_org_bus,
    normalize_bus_level,
    pcp_engine,
    record_degraded_organ,
)

# Optional gear-shifting / economy / bandit symbols (resolved via org_bus when available for monkeypatching).
try:
    from fractalpus.gear_shifting import (
        AdaptiveGearController,
        CoDelQueueDetector,
        aimd_concurrency_step,
        resolve_gear,
        usl_n_peak,
    )
except Exception:
    AdaptiveGearController = None  # type: ignore[assignment]
    CoDelQueueDetector = None  # type: ignore[assignment]
    aimd_concurrency_step = None  # type: ignore[assignment]
    resolve_gear = None  # type: ignore[assignment]
    usl_n_peak = None  # type: ignore[assignment]

try:
    from fractalpus.auto_transmission import select_transmission_gear_and_model
except Exception as _exc:
    record_degraded_organ("auto_transmission", _exc, context="role_routing_cell.import", emit_stderr=False)
    select_transmission_gear_and_model = None  # type: ignore[assignment]

try:
    from fractalpus.routing_economy import RoutingEconomy
except Exception:
    RoutingEconomy = None  # type: ignore[assignment]

try:
    from fractalpus.economics.pareto_bandit import (
        ArmSpec as _ParetoArmSpec,
        ParetoBandit as _ParetoBandit,
        TradeoffVector as _TradeoffVector,
        parse_tradeoff_vector as _parse_tradeoff_vector,
    )
except Exception as _exc:
    record_degraded_organ("pareto_bandit", _exc, context="role_routing_cell.import", emit_stderr=False)
    _ParetoArmSpec = None  # type: ignore[assignment]
    _ParetoBandit = None  # type: ignore[assignment]
    _TradeoffVector = None  # type: ignore[assignment]
    _parse_tradeoff_vector = None  # type: ignore[assignment]


def _resolve_pareto_tradeoff_vector(cfg: dict[str, Any] | None) -> Any:
    """Resolve BaRP TradeoffVector from config (routing/economics.tradeoff_vector) or balanced()."""
    if _TradeoffVector is None:
        return None
    if isinstance(cfg, dict):
        for section_name in ("routing", "economics", "gear_state"):
            sec = cfg.get(section_name)
            if not isinstance(sec, dict):
                continue
            raw_tv = sec.get("tradeoff_vector")
            if isinstance(raw_tv, str) and raw_tv.strip() and _parse_tradeoff_vector is not None:
                try:
                    return _parse_tradeoff_vector(raw_tv.strip())
                except Exception as exc:
                    record_degraded_organ("pareto_bandit", exc, context="parse_tradeoff_vector", emit_stderr=False)
            elif isinstance(raw_tv, dict):
                try:
                    return _TradeoffVector(
                        w_quality=float(raw_tv.get("w_quality", 0.50)),
                        w_cost=float(raw_tv.get("w_cost", 0.30)),
                        w_latency=float(raw_tv.get("w_latency", 0.20)),
                    )
                except Exception as exc:
                    record_degraded_organ("pareto_bandit", exc, context="dict_tradeoff_vector", emit_stderr=False)
    return _TradeoffVector.balanced()


def _evaluate_pareto_bandit_telemetry(
    *,
    candidate_models: list[str],
    cfg: dict[str, Any],
    allow_l0: bool,
    cwd: pathlib.Path | None,
    validate_fn: Any,
    ops_dir: pathlib.Path | None = None,
) -> dict[str, Any] | None:
    """Run lightweight ParetoBandit arm scoring over safe candidate models (fail-open)."""
    if _ParetoBandit is None or _ParetoArmSpec is None:
        return None
    safe_arms: list[str] = []
    seen: set[str] = set()
    for raw_m in candidate_models:
        cand = str(raw_m or "").strip()
        if not cand or cand in seen:
            continue
        try:
            resolved = config_loader.resolve_model_alias(cand, cfg)
            validate_fn(resolved, allow_l0=allow_l0, cwd=cwd)
        except Exception:
            continue
        if resolved not in seen:
            seen.add(resolved)
            safe_arms.append(resolved)
    if not safe_arms:
        return None
    try:
        tv = _resolve_pareto_tradeoff_vector(cfg)
        specs = [
            _ParetoArmSpec(
                arm_id=arm_id,
                initial_cost_usd=0.01 * (idx + 1),
                initial_latency_ms=400.0 + 150.0 * idx,
            )
            for idx, arm_id in enumerate(safe_arms)
        ]
        bandit = _ParetoBandit(arms=specs, tradeoff_vector=tv)
        decision = bandit.select_arm(tradeoff_vector=tv)
        return {
            "selected_arm": decision.arm_id,
            "score": round(float(decision.score), 6),
            "mixed_reward": round(float(decision.mixed_reward), 6),
            "alpha": round(float(decision.alpha), 6),
            "rho": round(float(decision.rho), 6),
            "lambda_t": round(float(decision.lambda_t), 6),
            "tradeoff_vector": [round(float(x), 6) for x in decision.tradeoff_vector.as_tuple()],
            "cpu_route_ms": round(float(decision.cpu_route_ms), 4),
            "surrogate_fallback_active": bool(decision.surrogate_fallback_active),
            "candidate_arms": safe_arms,
        }
    except Exception as exc:
        record_degraded_organ("pareto_bandit", exc, context="_evaluate_pareto_bandit_telemetry", ops_dir=ops_dir)
        return None


def resolve_default_model(
    level: str,
    *,
    explicit: str = "",
    cwd: pathlib.Path | None = None,
) -> str:
    norm_lvl = normalize_bus_level(level)
    cfg = config_loader.load_config(cwd)
    if explicit.strip():
        return config_loader.resolve_model_alias(explicit.strip(), cfg)
    return _resolve_tier_model_safe(norm_lvl, cfg=cfg, cwd=cwd)


_L0_CARBON_MODEL_EQUIVALENTS: frozenset[str] = frozenset({
    "gemini-4-carbon-high",
    "gemini-carbon-high",
})
_DRY_SLASH_CMD_RE = re.compile(r"^/(?:swarm|goal)(?:[ \t]*$|[ \t]+)", re.IGNORECASE)


def validate_child_model(
    model: str,
    *,
    allow_l0: bool = False,
    cwd: pathlib.Path | None = None,
) -> None:
    cfg = config_loader.load_config(cwd)
    resolved = config_loader.resolve_model_alias(str(model or "").strip(), cfg)
    banned, hit = config_loader.is_model_banned(resolved, allow_l0=allow_l0, cfg=cfg)
    allowed = set(config_loader.resolve_allowed_models(allow_l0=allow_l0, cfg=cfg))
    allowed_low = {str(m).strip().lower() for m in allowed if str(m).strip()}
    if allow_l0 and not banned and (allowed_low & _L0_CARBON_MODEL_EQUIVALENTS):
        for eq in _L0_CARBON_MODEL_EQUIVALENTS:
            if not config_loader.is_model_banned(eq, allow_l0=True, cfg=cfg)[0]:
                allowed.add(eq)
                allowed_low.add(eq)
    if banned or resolved.lower() not in allowed_low:
        reason = f"banned substring {hit!r}" if banned else f"not in allowed list {sorted(allowed)}"
        raise ValueError(
            f"Model {model!r} forbidden ({reason}; allow_l0={allow_l0}; "
            f"L0={config_loader.resolve_model('l0', cfg=cfg)}, "
            f"L1={config_loader.resolve_model('l1', cfg=cfg)}, "
            f"L2={config_loader.resolve_model('l2', cfg=cfg)}, "
            f"L3={_resolve_tier_model_safe('l3', cfg=cfg)}, "
            f"worker={config_loader.resolve_model('worker', cfg=cfg)})."
        )


def normalize_composable_role(role: str) -> str:
    """Normalize role slug (lowercase, '-'/' ' -> '_', collapse duplicate '_')."""
    val = str(role or "").strip().lower().replace("-", "_").replace(" ", "_")
    val = re.sub(r"_+", "_", val).strip("_")
    return val or "coordinator"


def _map_role_for_pcp_engine(role: str) -> str:
    norm = normalize_composable_role(role)
    valid_roles = set(getattr(pcp_engine, "VALID_ROLES", ("coordinator", "researcher", "builder", "skeptic")))
    if norm in valid_roles:
        return norm
    return _PCP_ENGINE_ROLE_FALLBACKS.get(norm, "coordinator")


_CODEL_DETECTORS: dict[str, Any] = {}
_LAST_DISPATCH_POLICY: dict[str, Any] = {}


def get_last_dispatch_policy() -> dict[str, Any]:
    """Return a deep copy of the last computed CoDel/AIMD/USL dispatch policy."""
    return copy.deepcopy(_LAST_DISPATCH_POLICY)


def reset_dispatch_policy_state() -> None:
    """Clear persistent CoDel detector and last dispatch policy state."""
    _CODEL_DETECTORS.clear()
    _LAST_DISPATCH_POLICY.clear()


def route_model_for_role(
    level: str,
    role: str,
    *,
    explicit: str = "",
    tags: list[str] | None = None,
    cwd: pathlib.Path | None = None,
    slot: str | None = None,
    epic: str | int | None = None,
    path: str | None = None,
    requested_gear: str | None = None,
    routing_state_path: pathlib.Path | str | None = None,
    task_context: dict[str, Any] | None = None,
    sojourn_time_s: float | None = None,
    current_concurrency: int | None = None,
    now_s: float | None = None,
    active_children: int | None = None,
    queue_depth: int | None = None,
    error_ratio: float | None = None,
    usl_alpha: float | None = None,
    usl_beta: float | None = None,
    title: str = "",
    brief_text: str = "",
    owned_globs: list[str] | None = None,
    retry_count: int = 0,
    use_jev: bool = True,
    emit_ledger: bool = True,
) -> str:
    """Select the cheapest policy-compliant model for (level, role, tags).

    Reads `models.role_overrides` defensively from `config_loader.load_config(cwd)`,
    integrates `gear_shifting` (`resolve_gear`, `AdaptiveGearController`,
    `CoDelQueueDetector`, `aimd_concurrency_step`, `usl_n_peak`) and `RoutingEconomy`
    when state/metrics are available (fail-open on missing state), routes
    `chief_of_staff` to cheap worker tier even at L1 when unconfigured, supports
    `level='l3'` safely with fallback defaults, and always enforces banned-model
    and allowlist rules fail-closed via `validate_child_model`.
    """
    global _LAST_DISPATCH_POLICY
    ob = get_org_bus()
    _resolve_gear = getattr(ob, "resolve_gear", resolve_gear)
    _AdaptiveGearController = getattr(ob, "AdaptiveGearController", AdaptiveGearController)
    _CoDelQueueDetector = getattr(ob, "CoDelQueueDetector", CoDelQueueDetector)
    _aimd_concurrency_step = getattr(ob, "aimd_concurrency_step", aimd_concurrency_step)
    _usl_n_peak = getattr(ob, "usl_n_peak", usl_n_peak)
    _RoutingEconomy = getattr(ob, "RoutingEconomy", RoutingEconomy)
    _select_tx = getattr(ob, "select_transmission_gear_and_model", select_transmission_gear_and_model)
    _validate_child = getattr(ob, "validate_child_model", validate_child_model)
    _resolve_default = getattr(ob, "resolve_default_model", resolve_default_model)

    norm_lvl = normalize_bus_level(level)
    norm_role = normalize_composable_role(role)
    allow_l0 = norm_lvl == "l0"
    cfg = config_loader.load_config(cwd)
    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    role_overrides = models_cfg.get("role_overrides") if isinstance(models_cfg.get("role_overrides"), dict) else {}
    norm_overrides = {normalize_composable_role(k): str(v or "").strip() for k, v in role_overrides.items() if str(v or "").strip()}

    explicit_stripped = explicit.strip()
    is_explicit_pin = bool(explicit_stripped) and explicit_stripped.lower() != "auto"
    if is_explicit_pin and isinstance(_LAST_DISPATCH_POLICY, dict):
        _LAST_DISPATCH_POLICY.pop("auto_transmission", None)
        _LAST_DISPATCH_POLICY.pop("thompson_bandit", None)
        _LAST_DISPATCH_POLICY.pop("pareto_bandit", None)

    gear_info: dict[str, Any] | None = None
    if _resolve_gear is not None and not is_explicit_pin:
        try:
            gear_info = _resolve_gear(
                cfg=cfg,
                slot=slot,
                epic=epic,
                path=path,
                requested_gear=requested_gear,
                override=bool(requested_gear),
            )
            if (
                _AdaptiveGearController is not None
                and sojourn_time_s is not None
                and _CoDelQueueDetector is not None
                and _aimd_concurrency_step is not None
                and _usl_n_peak is not None
            ):
                detector_key = str(slot or (f"epic:{epic}" if epic is not None else "") or norm_lvl or "org")
                det = _CODEL_DETECTORS.get(detector_key)
                if det is None:
                    det = _CoDelQueueDetector()
                    _CODEL_DETECTORS[detector_key] = det
                eff_now_s = float(now_s) if now_s is not None else time.monotonic()
                sojourn_f = float(sojourn_time_s)
                drop = bool(det.update(sojourn_f, now_s=eff_now_s))

                ctx = task_context if isinstance(task_context, dict) else {}
                cur_n = max(1, int(current_concurrency if current_concurrency is not None else (active_children or 1)))
                q_depth = float(queue_depth if queue_depth is not None else ctx.get("queue_depth", 0) or 0)
                act_ch = float(active_children if active_children is not None else ctx.get("active_children", cur_n) or cur_n)
                err_r = float(error_ratio if error_ratio is not None else ctx.get("error_ratio", 0.0) or 0.0)
                if usl_alpha is not None:
                    alpha_f = max(0.0, min(0.95, float(usl_alpha)))
                else:
                    alpha_f = max(0.0, min(0.95, 0.02 + min(0.4, q_depth * 0.02) + min(0.3, max(0.0, sojourn_f) / 600.0) + min(0.23, max(0.0, err_r) * 0.5)))
                if usl_beta is not None:
                    beta_f = max(0.0001, min(1.0, float(usl_beta)))
                else:
                    beta_f = max(0.0001, min(1.0, 0.005 + min(0.25, max(0.0, act_ch - 1.0) * 0.005) + min(0.2, max(0.0, err_r) * 0.1)))

                n_pk = _usl_n_peak(alpha_f, beta_f)
                rec_n = _aimd_concurrency_step(cur_n, sojourn_f, n_peak=n_pk, codel_drop=drop)
                _LAST_DISPATCH_POLICY = {
                    "gear": str(gear_info.get("gear") or "") if isinstance(gear_info, dict) else "",
                    "gear_models": dict(gear_info.get("models") or {}) if isinstance(gear_info, dict) and isinstance(gear_info.get("models"), dict) else {},
                    "codel_drop": drop,
                    "usl_alpha": alpha_f,
                    "usl_beta": beta_f,
                    "n_peak": n_pk,
                    "recommended_concurrency": rec_n,
                    "current_concurrency": cur_n,
                    "sojourn_time_s": sojourn_f,
                    "detector_key": detector_key,
                    "now_s": eff_now_s,
                }
        except Exception:
            gear_info = None

    economy_model = ""
    if (
        _RoutingEconomy is not None
        and not is_explicit_pin
        and norm_role not in norm_overrides
        and norm_lvl != "l0"
        and routing_state_path is not None
    ):
        state_p = pathlib.Path(routing_state_path)
        if state_p.is_file():
            try:
                econ = _RoutingEconomy(state_path=state_p)
                if getattr(econ, "mode", "shadow") == "active":
                    decision = econ.select_arm(task_context or {}, is_child=not allow_l0)
                    cand_model = str(getattr(decision, "model_or_tool", "") or "").strip()
                    if cand_model and cand_model != "local_jev_rule":
                        try:
                            resolved_cand = config_loader.resolve_model_alias(cand_model, cfg)
                            _validate_child(resolved_cand, allow_l0=allow_l0, cwd=cwd)
                            economy_model = resolved_cand
                        except Exception:
                            economy_model = ""
            except Exception:
                economy_model = ""

    auto_tx_model = ""
    tx_dict: dict[str, Any] = {}
    if (
        not is_explicit_pin
        and norm_lvl != "l0"
        and bool((cfg.get("gear_state") if isinstance(cfg.get("gear_state"), dict) else {}).get("auto_transmission", True))
        and norm_role not in norm_overrides
        and _select_tx is not None
    ):
        try:
            tx_decision = _select_tx(
                level=norm_lvl,
                role=norm_role,
                title=title,
                brief_text=brief_text,
                owned_globs=owned_globs,
                retry_count=retry_count,
                cfg=cfg,
                cwd=cwd,
                use_jev=use_jev,
                emit_ledger=emit_ledger,
                explicit_model="",
                requested_gear=requested_gear,
                slot=slot,
                epic=epic,
            )
            tx_dict = (
                tx_decision.to_dict()
                if hasattr(tx_decision, "to_dict")
                else (dict(tx_decision) if isinstance(tx_decision, dict) else {})
            )
            cand_at = str(tx_dict.get("selected_model") or "").strip()
            if cand_at:
                resolved_at = config_loader.resolve_model_alias(cand_at, cfg)
                _validate_child(resolved_at, allow_l0=allow_l0, cwd=cwd)
                auto_tx_model = resolved_at
                tx_dict["selected_model"] = resolved_at
                thompson_summary: dict[str, Any] = {
                    "context_key": tx_dict.get("context_key"),
                    "selected_gear": tx_dict.get("selected_gear") or tx_dict.get("gear"),
                    "posterior_mean": tx_dict.get("posterior_mean"),
                    "sampled_utility": tx_dict.get("sampled_utility"),
                    "bandit_source": tx_dict.get("bandit_source"),
                    "routing_engine": tx_dict.get("routing_engine"),
                    "selected_model": resolved_at,
                }
                if not isinstance(_LAST_DISPATCH_POLICY, dict):
                    _LAST_DISPATCH_POLICY = {}
                _LAST_DISPATCH_POLICY = {
                    **_LAST_DISPATCH_POLICY,
                    "auto_transmission": tx_dict,
                    "thompson_bandit": thompson_summary,
                }
        except Exception as exc:
            record_degraded_organ(
                "auto_transmission",
                exc,
                context=f"route_model_for_role:{norm_lvl}/{norm_role}",
                ops_dir=(cwd / ".ops") if cwd is not None else None,
            )
            auto_tx_model = ""

    gear_model = ""
    if (
        not is_explicit_pin
        and norm_lvl != "l0"
        and norm_role not in norm_overrides
        and not economy_model
        and requested_gear
        and isinstance(gear_info, dict)
        and isinstance(gear_info.get("models"), dict)
    ):
        tier_key = "worker" if norm_lvl == "worker" or norm_role == "chief_of_staff" else norm_lvl
        raw_gm = gear_info["models"].get(tier_key)
        cand_gm = ""
        if isinstance(raw_gm, (list, tuple)) and raw_gm:
            cand_gm = str(raw_gm[0] or "").strip()
        elif isinstance(raw_gm, str):
            cand_gm = raw_gm.strip()
        if cand_gm:
            try:
                resolved_gm = config_loader.resolve_model_alias(cand_gm, cfg)
                _validate_child(resolved_gm, allow_l0=allow_l0, cwd=cwd)
                gear_model = resolved_gm
            except Exception:
                gear_model = ""

    if is_explicit_pin:
        model = config_loader.resolve_model_alias(explicit_stripped, cfg)
    elif norm_role in norm_overrides:
        raw_ov = norm_overrides[norm_role]
        if raw_ov.lower() in ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent"):
            model = _resolve_tier_model_safe(raw_ov.lower(), cfg=cfg, cwd=cwd)
        else:
            model = config_loader.resolve_model_alias(raw_ov, cfg)
    elif economy_model:
        model = economy_model
    elif auto_tx_model:
        model = auto_tx_model
    elif gear_model:
        model = gear_model
    elif norm_lvl == "l0":
        model = config_loader.resolve_model("l0", cfg=cfg)
    elif norm_lvl == "l3":
        model = _resolve_tier_model_safe("l3", cfg=cfg, cwd=cwd)
    elif norm_role == "chief_of_staff":
        model = config_loader.resolve_model("worker", cfg=cfg)
    elif norm_lvl == "l1":
        model = config_loader.resolve_model("l1", cfg=cfg)
    elif norm_lvl in ("l2", "worker"):
        norm_tags = {normalize_composable_role(t) for t in (tags or []) if str(t).strip()}
        if norm_role in CHEAP_WORKER_ROLES or bool(norm_tags & CHEAP_WORKER_ROLES):
            model = config_loader.resolve_model("worker", cfg=cfg)
        else:
            model = _resolve_default(norm_lvl, cwd=cwd)
    else:
        model = _resolve_default(norm_lvl, cwd=cwd)

    _validate_child(model, allow_l0=allow_l0, cwd=cwd)

    if not is_explicit_pin:
        pareto_candidates: list[str] = []
        raw_tier_range = tx_dict.get("tier_range") if isinstance(tx_dict, dict) else None
        if isinstance(raw_tier_range, (list, tuple)):
            pareto_candidates.extend(str(m) for m in raw_tier_range if str(m).strip())
        if model not in pareto_candidates:
            pareto_candidates.append(model)
        pareto_summary = _evaluate_pareto_bandit_telemetry(
            candidate_models=pareto_candidates,
            cfg=cfg,
            allow_l0=allow_l0,
            cwd=cwd,
            validate_fn=_validate_child,
            ops_dir=(cwd / ".ops") if cwd is not None else None,
        )
        if pareto_summary is not None:
            if not isinstance(_LAST_DISPATCH_POLICY, dict):
                _LAST_DISPATCH_POLICY = {}
            _LAST_DISPATCH_POLICY = {**_LAST_DISPATCH_POLICY, "pareto_bandit": pareto_summary}

    return model


def build_dry_role_prompt(
    brief_text: str,
    *,
    level: str,
    role: str,
    plugin_root: pathlib.Path | None = None,
) -> str:
    """Zero-boilerplate DRY spawning helper (strictly read-only on `pcp/**`).

    Dynamically loads `<plugin_root>/pcp/levels/<norm_level>.md` and
    `<plugin_root>/pcp/roles/<norm_role>.md` if present on disk; falls back to a concise
    built-in header when a role/level file is missing. Preserves `/swarm` on line 1.
    """
    norm_lvl = normalize_bus_level(level)
    norm_role = normalize_composable_role(role)
    root = pathlib.Path(plugin_root) if plugin_root else pcp_engine.resolve_plugin_root()
    parts: list[str] = []

    level_path = root / "pcp" / "levels" / f"{norm_lvl}.md"
    if level_path.is_file():
        lvl_txt = level_path.read_text(encoding="utf-8-sig").strip()
        if lvl_txt:
            parts.append(lvl_txt)
    else:
        parts.append(
            f"## Level Contract: {norm_lvl.upper()}\n"
            f"Operate strictly within {norm_lvl.upper()} scope, routing, and reporting rules."
        )

    role_path = root / "pcp" / "roles" / f"{norm_role}.md"
    if role_path.is_file():
        role_txt = role_path.read_text(encoding="utf-8-sig").strip()
        if role_txt:
            parts.append(role_txt)
    else:
        parts.append(
            f"## Role Contract: {norm_role}\n"
            f"Execute this shift in the `{norm_role}` role with evidence-first precision."
        )

    header = "\n\n".join(parts).strip()
    if not header:
        return brief_text
    body = brief_text.strip()
    first_nl = body.find("\n")
    first_line = body if first_nl == -1 else body[:first_nl].rstrip("\r")
    if _DRY_SLASH_CMD_RE.match(first_line):
        if first_nl == -1:
            return f"{first_line}\n\n{header}\n"
        rest = body[first_nl + 1 :].lstrip()
        return f"{first_line}\n\n{header}\n\n{rest}\n" if rest else f"{first_line}\n\n{header}\n"
    return f"{header}\n\n{brief_text}"


def _parse_positive_int(raw: Any) -> int | None:
    """Parse a positive integer (>= 1), rejecting booleans and malformed values."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        try:
            val = int(raw.strip())
        except ValueError:
            return None
        return val if val >= 1 else None
    return None


def resolve_sniper_max_files(
    cwd: str | pathlib.Path | None = None,
    *,
    cfg: dict[str, Any] | None = None,
) -> int:
    """Resolve the configured sniper file cap with strict precedence.

    Precedence:
    1. `topology.sniper_max_files` (per-repo override)
    2. `adaptive_topology.sniper_max_files` (canonical plugin config default)
    3. `DEFAULT_SNIPER_MAX_FILES` (fallback)

    Invalid or non-positive values fall through to the next source.
    Does not read `operational_caps.max_sniper_files`.
    """
    if cfg is None:
        try:
            loaded_cfg = config_loader.load_config(str(cwd) if cwd else None)
        except Exception:
            return DEFAULT_SNIPER_MAX_FILES
    else:
        loaded_cfg = cfg
    if not isinstance(loaded_cfg, dict):
        return DEFAULT_SNIPER_MAX_FILES
    for section_name in ("topology", "adaptive_topology"):
        section = loaded_cfg.get(section_name)
        if not isinstance(section, dict):
            continue
        parsed = _parse_positive_int(section.get("sniper_max_files"))
        if parsed is not None:
            return parsed
    return DEFAULT_SNIPER_MAX_FILES


def validate_sniper_scope(
    files: list[str],
    *,
    max_files: int | None = None,
    cwd: str | pathlib.Path | None = None,
) -> list[str]:
    """Normalize and deduplicate sniper target files. Reject empty or > eff_max files."""
    ob = get_org_bus()
    if max_files is not None:
        eff_max = int(max_files)
    elif cwd is not None:
        eff_max = resolve_sniper_max_files(cwd=cwd)
    else:
        eff_max = MAX_SNIPER_FILES
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in files or []:
        norm = ob.normalize_owned_glob(str(raw))
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            normalized.append(norm)
    if not normalized:
        raise ValueError("Sniper mode requires at least 1 target file via `--sniper-file`.")
    if len(normalized) > eff_max:
        raise ValueError(
            f"Sniper mode is restricted to <={eff_max} files (got {len(normalized)}: {normalized}). "
            "Use a standard 4-tier L2 shift for broader changes."
        )
    return normalized
