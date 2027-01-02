"""Role routing, default model resolution, DRY role prompts, and sniper scope helpers."""
from __future__ import annotations

import copy
import json
import math
import pathlib
import re
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from fractalpus.slash_command_format import parse_leading_slash_command

from ._shared import (
    _PCP_ENGINE_ROLE_FALLBACKS,
    CHEAP_WORKER_ROLES,
    _resolve_tier_model_safe,
    config_loader,
    get_org_bus,
    normalize_bus_level,
    pcp_engine,
    record_degraded_organ,
)
from .bus_fault_injection_verifier import (
    BusFaultInjectionSuiteReport,
    FaultScenarioReceipt,  # noqa: F401
    run_bus_fault_injection_suite,
)
from .directory_lease_verifier import (
    LEASE_FENCE_CONFLICT,  # noqa: F401
    LeaseVerificationResult,
    verify_bus_directory_entries,
    verify_bus_directory_file,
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
    from fractalpus.routing_economy import HarnessKind, RoutingEconomy
except Exception:
    HarnessKind = None  # type: ignore[assignment]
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

try:
    from fractalpus.jev_features import (
        compute_action_propensity as _compute_action_propensity,
        extract_routing_feature_vector as _extract_routing_feature_vector,
    )
except Exception as _exc:
    record_degraded_organ("jev_features", _exc, context="role_routing_cell.import", emit_stderr=False)
    _compute_action_propensity = None  # type: ignore[assignment]
    _extract_routing_feature_vector = None  # type: ignore[assignment]

try:
    from fractalpus.native_cutover.dispatcher import (
        NativeHotPathDispatcher as _NativeHotPathDispatcher,
    )
except Exception as _exc:
    record_degraded_organ("native_cutover.dispatcher", _exc, context="role_routing_cell.import", emit_stderr=False)
    _NativeHotPathDispatcher = None  # type: ignore[assignment]

_VALID_WIRE_MESH_GEARS: frozenset[str] = frozenset({"eco", "cruise", "high", "overdrive"})
_WIRE_MESH_GEAR_ALIASES: dict[str, str] = {
    "balanced": "cruise",
    "turbo": "overdrive",
}
_TIER_TO_WIRE_MESH: dict[str, str] = {
    "l0": "L0",
    "l1": "L1",
    "l2": "L2",
    "l3": "L3",
    "worker": "L4",
}

_EFFORT_RANK: dict[str, int] = {
    "low": 1,
    "medium": 2,
    "high": 3,
    "xhigh": 4,
}


def _model_capability_rank(model: str | None) -> int | None:
    """Derive ordinal capability rank dynamically from family and effort suffix tokens."""
    low = str(model or "").strip().lower().replace("(", " ").replace(")", " ")
    if not low:
        return None
    tokens = [tok for tok in re.split(r"[\s_\-]+", low) if tok]
    if not tokens:
        return None
    family_base = 0
    if "neon" in tokens:
        family_base = 40
    elif "carbon" in tokens:
        family_base = 30
    elif "helium" in tokens:
        family_base = 10
    elif "flash" in tokens:
        family_base = 5
    else:
        return None
    effort_bonus = 0
    for tok in reversed(tokens):
        if tok in _EFFORT_RANK:
            effort_bonus = _EFFORT_RANK[tok] * 10
            break
    return family_base + effort_bonus


def _normalize_wire_mesh_gear(gear: str | None) -> str:
    """Normalize gear aliases (balanced->cruise, turbo->overdrive) into valid wire-mesh gears."""
    raw = gear.strip().lower() if isinstance(gear, str) else "cruise"
    raw = _WIRE_MESH_GEAR_ALIASES.get(raw, raw)
    return raw if raw in _VALID_WIRE_MESH_GEARS else "cruise"


_ROUTING_RECEIPT_LOCK = threading.Lock()


def emit_bus_routing_receipt(
    repo_root: pathlib.Path | str | None,
    *,
    selection_receipt: Mapping[str, Any],
    cache_hit: bool = False,
    source: str = "role_routing_cell",
) -> bool:
    """Append honest routing telemetry to ``<repo_root>/.ops/bus_routing_receipts.jsonl``.

    Matches the exact schema and path read by ``compounding_vitality_probe`` Loop 4
    (``routing_engine`` in ``{"native", "python_fallback"}``).
    """
    if repo_root is None:
        return False
    raw_engine = str(selection_receipt.get("engine") or "").strip().lower()
    norm_engine = "native" if raw_engine == "native" else "python_fallback"
    now_iso = str(selection_receipt.get("created_utc") or datetime.now(timezone.utc).isoformat())
    row = {
        "schema_version": "1.0",
        "ts_utc": now_iso,
        "created_utc": now_iso,
        "routing_engine": norm_engine,
        "engine": norm_engine,
        "level": str(selection_receipt.get("level") or "").strip().lower(),
        "role": str(selection_receipt.get("role") or "").strip().lower(),
        "model": str(selection_receipt.get("model") or "").strip(),
        "gear": str(selection_receipt.get("gear") or "").strip().lower(),
        "topology": str(selection_receipt.get("topology") or ""),
        "fallback_reason": selection_receipt.get("fallback_reason"),
        "binary_sha256": str(selection_receipt.get("binary_sha256") or "").strip().lower(),
        "cache_hit": bool(cache_hit),
        "source": str(source or "role_routing_cell"),
    }
    receipts_path = pathlib.Path(repo_root) / ".ops" / "bus_routing_receipts.jsonl"
    line = json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n"
    try:
        with _ROUTING_RECEIPT_LOCK:
            receipts_path.parent.mkdir(parents=True, exist_ok=True)
            with receipts_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        return True
    except OSError:
        return False


def _clamp_propensity(raw: Any, *, default: float = 1.0) -> float:
    """Return finite action propensity strictly bounded in ``(0.0, 1.0]``."""
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return max(1e-6, min(1.0, round(float(default), 6)))
    if not math.isfinite(val) or val <= 0.0:
        return 1e-6
    return max(1e-6, min(1.0, round(val, 6)))


def _estimate_subsystems_count(owned_globs: list[str] | None) -> int:
    """Estimate distinct subsystem count from owned globs."""
    if not owned_globs:
        return 1
    roots: set[str] = set()
    for raw in owned_globs:
        parts = [p for p in str(raw or "").replace("\\", "/").strip().split("/") if p and p != "."]
        if len(parts) >= 2:
            roots.add(f"{parts[0]}/{parts[1]}")
        elif parts:
            roots.add(parts[0])
    return max(1, len(roots))


def _dispatch_wire_mesh_route(
    *,
    norm_lvl: str,
    gear: str,
    model: str,
    owned_globs: list[str] | None,
    risk_high: bool,
    shared_contracts: bool,
    allow_l0: bool,
    cfg: dict[str, Any],
    cwd: pathlib.Path | None,
    validate_fn: Any,
    pass_model_hint: bool = False,
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Dispatch routing through verified ``fractalpus-native wire-mesh`` with fail-closed Python fallback."""
    eff_gear = _normalize_wire_mesh_gear(gear)
    mesh_tier = _TIER_TO_WIRE_MESH.get(norm_lvl, "L2")
    n_files = max(1, len(owned_globs)) if owned_globs else 1
    n_subsystems = _estimate_subsystems_count(owned_globs)
    has_explicit_globs = bool(owned_globs)
    is_isolated_single = (
        (has_explicit_globs or norm_lvl not in {"l0", "l1"})
        and n_subsystems <= 1
        and not shared_contracts
        and not risk_high
    )
    if is_isolated_single:
        py_topo = "SingleAgent" if n_files <= 2 else "TwoTierLean"
    else:
        py_topo = "Heterogeneous4Tier"

    def _py_fallback(
        reason: str,
        *,
        tier_pin_applied: bool = False,
        tier_pin_reason: str | None = None,
        native_stderr: str = "",
    ) -> dict[str, Any]:
        return {
            "topology": py_topo,
            "selected_model": model,
            "tier": mesh_tier,
            "gear": eff_gear,
            "engine": "python",
            "fallback_reason": reason,
            "tier_pin_applied": tier_pin_applied,
            "tier_pin_reason": tier_pin_reason,
            "native_stderr": native_stderr,
            "binary_sha256": "",
        }

    # L0 tier pin: default L0 is Gemini Neon (XHigh) or Carbon;
    # never let an older native wire-mesh binary reject or silently override L0.
    # Emit explicit tier-pin transparency metadata so it never masquerades as a silent config override.
    norm_model_low = model.strip().lower()
    if allow_l0 and norm_model_low in _L0_NEON_XHIGH_MODEL_EQUIVALENTS:
        sys.stderr.write(
            f"[role_routing] L0 tier pin applied: model={model!r} reason=l0_neon_xhigh_tier_pin "
            f"(explicit tier pin bypassing native wire-mesh, not a silent config override)\n"
        )
        return _py_fallback(
            "l0_neon_xhigh_tier_pin",
            tier_pin_applied=True,
            tier_pin_reason="l0_neon_xhigh_tier_pin",
        )
    if allow_l0 and norm_model_low in _L0_CARBON_MODEL_EQUIVALENTS:
        sys.stderr.write(
            f"[role_routing] L0 tier pin applied: model={model!r} reason=l0_rev64_carbon_tier_pin "
            f"(explicit tier pin bypassing native wire-mesh, not a silent config override)\n"
        )
        return _py_fallback(
            "l0_rev64_carbon_tier_pin",
            tier_pin_applied=True,
            tier_pin_reason="l0_rev64_carbon_tier_pin",
        )

    if not emit_ledger:
        return _py_fallback("read_only_probe")

    if _NativeHotPathDispatcher is None:
        return _py_fallback("native_dispatcher_unavailable")

    argv = [
        "route",
        "--tier", mesh_tier,
        "--gear", eff_gear,
        "--files", str(n_files),
        "--subsystems", str(n_subsystems),
    ]
    if pass_model_hint and model:
        argv.extend(["--model", model])
    if shared_contracts:
        argv.append("--shared-contracts")
    if risk_high:
        argv.append("--risk-high")

    repo_root = pathlib.Path(cwd) if cwd is not None else pathlib.Path.cwd()
    try:
        # Windows cold-spawn of fractalpus-native.exe wire-mesh route takes ~1.4-3.3s
        # under heavy load (and higher under parallel launch bursts); 15.0s prevents
        # false native_timeout + breaker trips while staying strictly bounded.
        dispatcher = _NativeHotPathDispatcher(repo_root=repo_root, timeout_s=15.0)
        res = dispatcher.dispatch(
            "wire-mesh",
            argv,
            fallback_fn=lambda: _py_fallback("native_circuit_or_unavailable"),
            parse_json=True,
        )
    except Exception as exc:
        err_detail = f"{type(exc).__name__}: {exc}"
        sys.stderr.write(f"[wire-mesh] dispatch error (fallback to python): {err_detail}\n")
        return _py_fallback(f"dispatch_error:{type(exc).__name__}", native_stderr=err_detail)

    native_stderr = str(getattr(res, "stderr", "") or "").strip()
    if not res.used_native or not isinstance(res.value, dict):
        reason = str(res.reason or "python_fallback")
        if native_stderr:
            sys.stderr.write(f"[wire-mesh] stderr on fallback ({reason}): {native_stderr}\n")
        return _py_fallback(reason, native_stderr=native_stderr)

    native_val = dict(res.value)
    cand_model = str(native_val.get("selected_model") or "").strip()
    if cand_model:
        try:
            resolved_cand = config_loader.resolve_model_alias(cand_model, cfg)
            validate_fn(resolved_cand, allow_l0=allow_l0, cwd=cwd)
            native_val["selected_model"] = resolved_cand
        except Exception as exc:
            err_detail = f"{type(exc).__name__}: {exc}"
            combined_stderr = f"{native_stderr}; {err_detail}".strip("; ") if native_stderr else err_detail
            sys.stderr.write(f"[wire-mesh] native model failed policy validation: {combined_stderr}\n")
            return _py_fallback("native_model_failed_policy_validation", native_stderr=combined_stderr)
    else:
        native_val["selected_model"] = model

    native_val["engine"] = "native"
    native_val["fallback_reason"] = None
    native_val["tier_pin_applied"] = False
    native_val["tier_pin_reason"] = None
    native_val["native_stderr"] = native_stderr
    native_val["binary_sha256"] = str(res.binary_sha256 or "")
    return native_val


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


_L0_NEON_XHIGH_MODEL_EQUIVALENTS: frozenset[str] = frozenset({
    "gemini-4-neon-xhigh",
    "gemini-neon-xhigh",
    "gemini neon (xhigh)",
    "gemini neon xhigh",
    "orchestrator (neon)",
    "orchestrator-neon",
    "orchestrator-neon-xhigh",
    "orchestrator_neon",
    "orchestrator_neon_xhigh",
    "orchestrator · neon high",
    "orchestrator · neon xhigh",
})
_L0_CARBON_MODEL_EQUIVALENTS: frozenset[str] = frozenset({
    "gemini-4-carbon-high",
    "gemini-carbon-high",
    "orchestrator (carbon)",
    "orchestrator-carbon",
    "orchestrator-carbon-high",
    "orchestrator_carbon",
    "orchestrator_carbon_high",
    "orchestrator · carbon high",
})


def validate_child_model(
    model: str,
    *,
    allow_l0: bool = False,
    cwd: pathlib.Path | None = None,
) -> None:
    cfg = config_loader.load_config(cwd)
    raw_model = str(model or "").strip()
    resolved = config_loader.resolve_model_alias(raw_model, cfg)
    banned, hit = config_loader.is_model_banned(raw_model, allow_l0=allow_l0, cfg=cfg)
    allowed = set(config_loader.resolve_allowed_models(allow_l0=allow_l0, cfg=cfg))
    allowed_low = {str(m).strip().lower() for m in allowed if str(m).strip()}
    if allow_l0 and not banned:
        for equiv_group in (_L0_NEON_XHIGH_MODEL_EQUIVALENTS, _L0_CARBON_MODEL_EQUIVALENTS):
            if allowed_low & equiv_group:
                for eq in equiv_group:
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
        _LAST_DISPATCH_POLICY.pop("routing_economy", None)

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

    ctx_dict = task_context if isinstance(task_context, dict) else {}
    routing_task: dict[str, Any] = {
        **ctx_dict,
        "title": title or str(ctx_dict.get("title") or ""),
        "description": brief_text or str(ctx_dict.get("description") or ""),
        "tier": norm_lvl,
        "role": norm_role,
        "retries": retry_count,
    }
    if owned_globs:
        routing_task["owned_globs"] = list(owned_globs)
        routing_task.setdefault("file_count", len(owned_globs))

    economy_model = ""
    econ_telemetry: dict[str, Any] = {
        "invoked": False,
        "applied": False,
        "mode": None,
        "selected_arm": None,
        "selected_model": None,
        "fallback_reason": None,
        "state_path": "",
        "state_exists": False,
    }
    if _RoutingEconomy is None and not hasattr(ob, "RoutingEconomy"):
        try:
            from fractalpus.routing_economy import RoutingEconomy as _LazyRoutingEconomy

            _RoutingEconomy = _LazyRoutingEconomy
        except Exception:
            pass
    if _RoutingEconomy is None:
        econ_telemetry["fallback_reason"] = "routing_economy_unavailable"
    elif is_explicit_pin:
        econ_telemetry["fallback_reason"] = "explicit_pin"
    elif norm_lvl == "l0":
        econ_telemetry["fallback_reason"] = "l0_tier_pin"
    elif norm_role in norm_overrides:
        econ_telemetry["fallback_reason"] = "role_override"
    else:
        state_p: pathlib.Path | None = None
        if routing_state_path is not None:
            state_p = pathlib.Path(routing_state_path)
        elif emit_ledger:
            state_p = (pathlib.Path(cwd) if cwd is not None else pathlib.Path.cwd()) / ".ops" / "routing_economy_state.json"

        if state_p is not None:
            econ_telemetry["state_path"] = str(state_p)
            try:
                econ_telemetry["state_exists"] = state_p.is_file()
            except OSError:
                econ_telemetry["state_exists"] = False

        try:
            try:
                econ = (
                    _RoutingEconomy(state_path=state_p, config=cfg)
                    if state_p is not None
                    else _RoutingEconomy(config=cfg)
                )
            except TypeError:
                econ = _RoutingEconomy(state_path=state_p) if state_p is not None else _RoutingEconomy()
            econ_mode = str(getattr(econ, "mode", "active") or "active").strip().lower()
            econ_telemetry["invoked"] = True
            econ_telemetry["mode"] = econ_mode
            if state_p is not None:
                try:
                    econ_telemetry["state_exists"] = state_p.is_file()
                except OSError:
                    econ_telemetry["state_exists"] = False
            if econ_mode == "active":
                is_calibrated_fn = getattr(econ, "is_calibrated", None)
                calibrated = True
                if callable(is_calibrated_fn):
                    total_obs_fn = getattr(econ, "total_observations", None)
                    min_cal_fn = getattr(econ, "min_calibration_samples", None)
                    try:
                        total_obs = int(total_obs_fn()) if callable(total_obs_fn) else 0
                    except (TypeError, ValueError, RuntimeError):
                        total_obs = 0
                    try:
                        min_cal = int(min_cal_fn()) if callable(min_cal_fn) else 0
                    except (TypeError, ValueError, RuntimeError):
                        min_cal = 0
                    try:
                        calibrated = bool(is_calibrated_fn())
                    except (TypeError, ValueError, RuntimeError):
                        calibrated = False
                    econ_telemetry["total_observations"] = total_obs
                    econ_telemetry["min_calibration_samples"] = min_cal
                    econ_telemetry["calibrated"] = calibrated
                allowed_models_set = set(config_loader.resolve_allowed_models(allow_l0=allow_l0, cfg=cfg))
                if allow_l0:
                    allowed_low = {str(m).strip().lower() for m in allowed_models_set if str(m).strip()}
                    for equiv_group in (_L0_NEON_XHIGH_MODEL_EQUIVALENTS, _L0_CARBON_MODEL_EQUIVALENTS):
                        if allowed_low & equiv_group:
                            for eq in equiv_group:
                                if not config_loader.is_model_banned(eq, allow_l0=True, cfg=cfg)[0]:
                                    allowed_models_set.add(eq)
                allowed_harnesses = (HarnessKind.GEMINI,) if HarnessKind is not None else ("gemini",)
                try:
                    decision = econ.select_arm(
                        routing_task,
                        is_child=not allow_l0,
                        level=norm_lvl,
                        allowed_models=sorted(allowed_models_set),
                        allowed_harnesses=allowed_harnesses,
                    )
                except TypeError:
                    decision = econ.select_arm(routing_task, is_child=not allow_l0)
                sel_arm = str(getattr(decision, "arm_id", "") or "").strip()
                cand_model = str(getattr(decision, "model_or_tool", "") or "").strip()
                econ_telemetry["selected_arm"] = sel_arm or None
                econ_telemetry["selected_model"] = cand_model or None
                if not cand_model or cand_model == "local_jev_rule":
                    econ_telemetry["fallback_reason"] = "non_model_arm"
                else:
                    try:
                        resolved_cand = config_loader.resolve_model_alias(cand_model, cfg)
                        _validate_child(resolved_cand, allow_l0=allow_l0, cwd=cwd)
                        economy_model = resolved_cand
                        econ_telemetry["selected_model"] = resolved_cand
                        econ_telemetry["applied"] = True
                    except Exception:
                        economy_model = ""
                        econ_telemetry["fallback_reason"] = "candidate_failed_policy_validation"
            else:
                econ_telemetry["fallback_reason"] = f"mode_{econ_mode}"
        except Exception as exc:
            economy_model = ""
            econ_telemetry["fallback_reason"] = f"error:{type(exc).__name__}"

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
                ops_dir=(cwd / ".ops") if (cwd is not None and emit_ledger) else None,
            )
            auto_tx_model = ""

    if econ_telemetry.get("calibrated") is False and auto_tx_model:
        economy_model = ""
        econ_telemetry["applied"] = False
        econ_telemetry["fallback_reason"] = "uncalibrated_cold_start"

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
    elif norm_lvl == "l0":
        model = config_loader.resolve_model("l0", cfg=cfg)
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

    eff_gear_pre = _normalize_wire_mesh_gear(
        (
            str(tx_dict.get("selected_gear") or tx_dict.get("gear") or "")
            if isinstance(tx_dict, dict)
            else ""
        )
        or (
            str(gear_info.get("gear") or "")
            if isinstance(gear_info, dict)
            else ""
        )
        or str(requested_gear or "cruise")
    )
    auto_tx_clamp_reason: str | None = None
    auto_tx_clamped_from: str | None = None
    if (
        not is_explicit_pin
        and norm_lvl != "l0"
        and norm_role not in norm_overrides
        and (economy_model or auto_tx_model)
    ):
        tier_cfg_key = (
            "worker"
            if (norm_lvl == "worker" or norm_role == "chief_of_staff")
            else norm_lvl
        )
        raw_tier_cfg_model = str(models_cfg.get(tier_cfg_key) or "").strip()
        if raw_tier_cfg_model:
            resolved_tier_cfg_model = config_loader.resolve_model_alias(
                raw_tier_cfg_model, cfg
            )
            try:
                _validate_child(resolved_tier_cfg_model, allow_l0=allow_l0, cwd=cwd)
            except Exception:
                resolved_tier_cfg_model = ""
            if resolved_tier_cfg_model and resolved_tier_cfg_model.lower() != model.lower():
                auto_rank = _model_capability_rank(model)
                cfg_rank = _model_capability_rank(resolved_tier_cfg_model)
                if eff_gear_pre == "overdrive" and (
                    auto_rank is None or cfg_rank is None or auto_rank < cfg_rank
                ):
                    auto_tx_clamped_from = model
                    auto_tx_clamp_reason = "auto_tx_clamped_below_models_cfg"
                    model = resolved_tier_cfg_model
                elif (
                    auto_rank is not None
                    and cfg_rank is not None
                    and auto_rank < cfg_rank
                ):
                    auto_tx_clamped_from = model
                    auto_tx_clamp_reason = "auto_tx_clamped_below_models_cfg"
                    model = resolved_tier_cfg_model

    rfv_dict: dict[str, Any] | None = None
    feature_hash = ""
    risk_high = False
    shared_contracts = bool(ctx_dict.get("shared_contracts"))
    if _extract_routing_feature_vector is not None:
        try:
            rfv = _extract_routing_feature_vector(routing_task)
            rfv_dict = rfv.to_dict()
            feature_hash = rfv.feature_hash()
            risk_high = rfv.risk_tier in ("R2", "R3")
            shared_contracts = shared_contracts or rfv.has_cycle
        except Exception as exc:
            record_degraded_organ("jev_features", exc, context="extract_routing_feature_vector", emit_stderr=False)

    eff_gear = _normalize_wire_mesh_gear(
        (
            str(tx_dict.get("selected_gear") or tx_dict.get("gear") or "")
            if isinstance(tx_dict, dict)
            else ""
        )
        or (
            str(gear_info.get("gear") or "")
            if isinstance(gear_info, dict)
            else ""
        )
        or str(requested_gear or "cruise")
    )

    if not is_explicit_pin:
        mesh_res = _dispatch_wire_mesh_route(
            norm_lvl=norm_lvl,
            gear=eff_gear,
            model=model,
            owned_globs=owned_globs,
            risk_high=risk_high,
            shared_contracts=shared_contracts,
            allow_l0=allow_l0,
            cfg=cfg,
            cwd=cwd,
            validate_fn=_validate_child,
            pass_model_hint=bool(model),
            emit_ledger=bool(emit_ledger),
        )
        engine = str(mesh_res.get("engine") or "python")
        mesh_fallback_reason = mesh_res.get("fallback_reason")
        mesh_topology = str(mesh_res.get("topology") or "")
        mesh_sha = str(mesh_res.get("binary_sha256") or "")
        # Only allow native wire-mesh to update model when auto-selected, policy-valid,
        # inside the active gear's tier_range, and above the L1 tier floor.
        cand_mesh_model = str(mesh_res.get("selected_model") or "").strip()
        if engine == "native" and cand_mesh_model and norm_lvl != "l0" and norm_role not in norm_overrides:
            try:
                resolved_mesh_model = config_loader.resolve_model_alias(cand_mesh_model, cfg)
                _validate_child(resolved_mesh_model, allow_l0=allow_l0, cwd=cwd)
                raw_tx_tier_range = tx_dict.get("tier_range") if isinstance(tx_dict, dict) else None
                tier_range_allowed: set[str] = set()
                if isinstance(raw_tx_tier_range, (list, tuple)):
                    for raw_rm in raw_tx_tier_range:
                        rm_str = str(raw_rm or "").strip()
                        if rm_str:
                            tier_range_allowed.add(
                                config_loader.resolve_model_alias(rm_str, cfg).strip().lower()
                            )
                resolved_mesh_low = resolved_mesh_model.strip().lower()
                in_tier_range = (not tier_range_allowed) or (
                    resolved_mesh_low in tier_range_allowed
                )
                l1_floor_ok = not (
                    norm_lvl == "l1"
                    and eff_gear != "eco"
                    and resolved_mesh_low.endswith("-low")
                )
                if in_tier_range and l1_floor_ok:
                    model = resolved_mesh_model
                elif not l1_floor_ok or norm_lvl == "l1":
                    engine = "python"
                    mesh_fallback_reason = "native_model_below_tier_floor"
                else:
                    engine = "python"
                    mesh_fallback_reason = "native_model_outside_tier_range"
            except Exception:
                engine = "python"
                mesh_fallback_reason = "native_model_rejected_post_dispatch"
    else:
        mesh_res = {
            "topology": "ExplicitPin",
            "selected_model": model,
            "tier": _TIER_TO_WIRE_MESH.get(norm_lvl, "L2"),
            "gear": eff_gear,
            "engine": "python",
            "fallback_reason": "explicit_pin",
            "binary_sha256": "",
        }
        engine = "python"
        mesh_fallback_reason = "explicit_pin"
        mesh_topology = "ExplicitPin"
        mesh_sha = ""

    propensity = 1.0
    if not is_explicit_pin:
        if isinstance(tx_dict, dict) and tx_dict.get("propensity") is not None:
            propensity = _clamp_propensity(tx_dict.get("propensity"))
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
            ops_dir=(cwd / ".ops") if (cwd is not None and emit_ledger) else None,
        )
        if pareto_summary is not None:
            if not isinstance(_LAST_DISPATCH_POLICY, dict):
                _LAST_DISPATCH_POLICY = {}
            _LAST_DISPATCH_POLICY = {**_LAST_DISPATCH_POLICY, "pareto_bandit": pareto_summary}
            if (
                propensity == 1.0
                and len(pareto_candidates) > 1
                and _compute_action_propensity is not None
            ):
                arm_scores = {
                    str(c): float(pareto_summary.get("score", 0.5)) if c == pareto_summary.get("selected_arm") else 0.0
                    for c in pareto_candidates
                }
                propensity = _clamp_propensity(_compute_action_propensity(arm_scores, model))

    dp_cur = _LAST_DISPATCH_POLICY if isinstance(_LAST_DISPATCH_POLICY, dict) else {}
    ctx_bind = ctx_dict.get("pre_dispatch_binding") if isinstance(ctx_dict.get("pre_dispatch_binding"), dict) else None
    dp_bind = dp_cur.get("pre_dispatch_binding") if isinstance(dp_cur.get("pre_dispatch_binding"), dict) else None
    eff_bind = ctx_bind if ctx_bind is not None else dp_bind
    ctx_sr = ctx_dict.get("selection_receipt") if isinstance(ctx_dict.get("selection_receipt"), dict) else None
    dp_sr = dp_cur.get("selection_receipt") if isinstance(dp_cur.get("selection_receipt"), dict) else None
    eff_sr_src = ctx_sr if ctx_sr is not None else dp_sr

    bind_arm = eff_bind.get("routing_arm") if isinstance(eff_bind, dict) else None
    bind_arm_oid = bind_arm.get("overlay_id") if isinstance(bind_arm, dict) else ""
    raw_overlay_candidates = (
        ctx_dict.get("overlay_id"),
        eff_bind.get("overlay_id") if isinstance(eff_bind, dict) else "",
        bind_arm_oid,
        eff_sr_src.get("overlay_id") if isinstance(eff_sr_src, dict) else "",
        dp_cur.get("overlay_id"),
        eff_bind.get("role_id") if isinstance(eff_bind, dict) else "",
    )
    explicit_overlay_id = next(
        (str(val).strip() for val in raw_overlay_candidates if isinstance(val, str) and val.strip()),
        "",
    )
    eff_overlay_id = ""
    if explicit_overlay_id:
        sr_seed = dict(eff_sr_src) if isinstance(eff_sr_src, dict) else {}
        if not str(sr_seed.get("overlay_id") or "").strip():
            sr_seed["overlay_id"] = explicit_overlay_id
        try:
            from fractalpus.bus.launch_cells.context_binding import propagate_overlay_id

            eff_overlay_id = propagate_overlay_id(
                pre_dispatch_binding=dict(eff_bind) if isinstance(eff_bind, dict) else None,
                selection_receipt=sr_seed,
                role=norm_role,
                is_coordinator=norm_lvl in ("l0", "l1", "l2"),
            )
        except Exception:
            eff_overlay_id = explicit_overlay_id

    selection_receipt: dict[str, Any] = {
        "schema_version": "1.0",
        "level": norm_lvl,
        "role": norm_role,
        "model": model,
        "gear": eff_gear,
        "propensity": _clamp_propensity(propensity),
        "overlay_id": eff_overlay_id,
        "feature_hash": feature_hash,
        "feature_vector_schema": "1.0" if rfv_dict is not None else "",
        "engine": "native" if engine == "native" else "python",
        "topology": mesh_topology,
        "fallback_reason": mesh_fallback_reason,
        "auto_tx_clamp_reason": auto_tx_clamp_reason,
        "auto_tx_clamped_from": auto_tx_clamped_from,
        "tier_pin_applied": bool(mesh_res.get("tier_pin_applied", False)),
        "tier_pin_reason": mesh_res.get("tier_pin_reason"),
        "native_stderr": str(mesh_res.get("native_stderr") or ""),
        "binary_sha256": mesh_sha,
        "routing_economy": dict(econ_telemetry),
        "created_utc": datetime.now(timezone.utc).isoformat(),
    }
    if not isinstance(_LAST_DISPATCH_POLICY, dict):
        _LAST_DISPATCH_POLICY = {}
    _LAST_DISPATCH_POLICY = {
        **_LAST_DISPATCH_POLICY,
        "wire_mesh": mesh_res,
        "routing_economy": dict(econ_telemetry),
        "routing_engine": selection_receipt["engine"],
        "propensity": selection_receipt["propensity"],
        "feature_hash": feature_hash,
        "feature_vector": rfv_dict,
        "selection_receipt": selection_receipt,
    }
    if eff_overlay_id:
        _LAST_DISPATCH_POLICY["overlay_id"] = eff_overlay_id

    if emit_ledger and not is_explicit_pin and cwd is not None:
        emit_bus_routing_receipt(
            cwd,
            selection_receipt=selection_receipt,
            cache_hit=False,
            source="role_routing_cell",
        )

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
        lvl_txt = config_loader.render_template_vars(
            level_path.read_text(encoding="utf-8-sig").strip(),
            cwd=root,
        )
        if lvl_txt:
            parts.append(lvl_txt)
    else:
        parts.append(
            f"## Level Contract: {norm_lvl.upper()}\n"
            f"Operate strictly within {norm_lvl.upper()} scope, routing, and reporting rules."
        )

    role_path = root / "pcp" / "roles" / f"{norm_role}.md"
    if role_path.is_file():
        role_txt = config_loader.render_template_vars(
            role_path.read_text(encoding="utf-8-sig").strip(),
            cwd=root,
        )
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
    leading_cmd, _ = parse_leading_slash_command(first_line)
    if leading_cmd in ("swarm", "goal"):
        if first_nl == -1:
            return f"{first_line}\n\n{header}\n"
        rest = body[first_nl + 1 :].lstrip()
        return f"{first_line}\n\n{header}\n\n{rest}\n" if rest else f"{first_line}\n\n{header}\n"
    return f"{header}\n\n{brief_text}"


def validate_sniper_scope(
    files: list[str],
    *,
    max_files: int | None = None,
    cwd: str | pathlib.Path | None = None,
) -> list[str]:
    """Normalize and deduplicate sniper target files.

    Enforces factual safety & path hygiene invariants only (non-empty list,
    valid normalized repo-relative paths, no traversal/absolute escapes).
    Never rejects coherent multi-file snipers based on integer file count
    (Programs vs Intelligence); ``max_files`` and ``cwd`` are retained for
    backwards-compatible call signatures.
    """
    _ = (max_files, cwd)
    ob = get_org_bus()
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
    return normalized


def verify_role_directory_leases(
    entries_or_path: str | pathlib.Path | Sequence[Mapping[str, Any]] | Mapping[str, Any],
    *,
    baseline_rotation_seq: Mapping[str, int] | None = None,
) -> LeaseVerificationResult:
    """Verify bus directory lease fencing invariants from a file path or in-memory payload."""
    if isinstance(entries_or_path, (str, pathlib.Path)):
        return verify_bus_directory_file(
            entries_or_path,
            baseline_rotation_seq=baseline_rotation_seq,
        )
    return verify_bus_directory_entries(
        entries_or_path,
        baseline_rotation_seq=baseline_rotation_seq,
    )


def verify_bus_fault_injection(
    route_fn: Any | None = None,
) -> BusFaultInjectionSuiteReport:
    """Execute the deterministic bus fault-injection and route-recovery verifier suite."""
    return run_bus_fault_injection_suite(route_fn=route_fn)
