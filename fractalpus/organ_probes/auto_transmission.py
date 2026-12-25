"""Organ probe cell: Automatic Transmission / Gear Shifting."""

from __future__ import annotations

import inspect
import sys
from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _DEMOTING_TARGETS,
    _DISABLED_MODES,
    _L1_DEMOTING_OVERRIDE_ROLES,
    _L2_DEMOTING_OVERRIDE_ROLES,
    _ensure_import_path,
    _is_low_tier_model,
    _is_nonempty_file,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
)


def _inspect_auto_transmission_cfg(
    cfg: dict[str, Any], label: str
) -> tuple[list[str], list[str], dict[str, int]]:
    shadow_issues: list[str] = []
    bypass_issues: list[str] = []
    fanout_caps: dict[str, int] = {}

    ar = cfg.get("adaptive_routing") if isinstance(cfg.get("adaptive_routing"), dict) else {}
    mode = ar.get("mode")
    if isinstance(mode, bool):
        if not mode:
            shadow_issues.append(f"{label}: adaptive_routing.mode is False")
    elif isinstance(mode, str):
        if mode.strip().lower() in _DISABLED_MODES:
            shadow_issues.append(f"{label}: adaptive_routing.mode={mode!r}")

    gs = cfg.get("gear_state") if isinstance(cfg.get("gear_state"), dict) else {}
    if gs.get("auto_transmission") is False:
        bypass_issues.append(f"{label}: gear_state.auto_transmission is False")

    models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    role_overrides = models.get("role_overrides") if isinstance(models.get("role_overrides"), dict) else {}
    for role in _L1_DEMOTING_OVERRIDE_ROLES + _L2_DEMOTING_OVERRIDE_ROLES:
        target = role_overrides.get(role)
        if isinstance(target, str) and target.strip().lower() in _DEMOTING_TARGETS:
            bypass_issues.append(f"{label}: models.role_overrides[{role!r}]={target!r}")

    gears = cfg.get("gears") if isinstance(cfg.get("gears"), dict) else {}
    for gear_name, gear_spec in gears.items():
        if isinstance(gear_spec, dict):
            cap = gear_spec.get("fanout_cap")
            if isinstance(cap, int) and not isinstance(cap, bool):
                fanout_caps[f"{label}.{gear_name}"] = cap

    return shadow_issues, bypass_issues, fanout_caps


@register_organ_probe(
    id="auto_transmission",
    name="Automatic Transmission / Gear Shifting",
    required=True,
    optional_until_merged=False,
    order=10,
)
def audit_auto_transmission(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    shipped_cfg = ctx.shipped_cfg
    active_cfg = ctx.active_cfg
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves
    config_override = ctx.config_override

    # L1: Inspect BOTH shipped and active config.
    s_shadow, s_bypass, s_caps = _inspect_auto_transmission_cfg(shipped_cfg, "shipped")
    a_shadow, a_bypass, a_caps = _inspect_auto_transmission_cfg(active_cfg, "active")

    shadow_issues = s_shadow + a_shadow
    bypass_issues = s_bypass + a_bypass
    fanout_caps = {**s_caps, **a_caps}

    l1_verdict: str | None = None
    if bypass_issues or shadow_issues:
        # Precedence: BYPASSED > SHADOW_ONLY
        if bypass_issues:
            l1_verdict = "BYPASSED"
        else:
            l1_verdict = "SHADOW_ONLY"
        l1_status = "fail"
        parts = bypass_issues + shadow_issues
        if fanout_caps:
            parts.append(f"non-null fanout_cap warnings: {fanout_caps}")
        l1_detail = "; ".join(parts)
    else:
        l1_status = "pass"
        l1_detail = "Shipped and active configs have auto_transmission enabled without L1/L2 demoting overrides."
        if fanout_caps:
            l1_detail += f" (warn: non-null fanout_caps={fanout_caps})"

    l1 = _make_level(
        l1_status,
        l1_detail,
        {
            "shadow_issues": shadow_issues,
            "bypass_issues": bypass_issues,
            "fanout_caps": fanout_caps,
        },
    )

    # L2: Zero-flag runtime check.
    l2_verdict: str | None = None
    if config_override is not None:
        if config_override.get("_simulate_half_wired"):
            l2_verdict = "HALF_WIRED"
            l2 = _make_level(
                "fail",
                "Simulated half-wired runtime via config_override._simulate_half_wired.",
                {"mode": "config_override"},
            )
        else:
            ov_shadow, ov_bypass, ov_caps = _inspect_auto_transmission_cfg(active_cfg, "override")
            if ov_bypass:
                l2_verdict = "BYPASSED"
                l2 = _make_level(
                    "fail",
                    "Zero-flag routing bypassed under override config: " + "; ".join(ov_bypass),
                    {"mode": "config_override", "bypass_issues": ov_bypass, "fanout_caps": ov_caps},
                )
            elif ov_shadow:
                l2_verdict = "SHADOW_ONLY"
                l2 = _make_level(
                    "fail",
                    "Zero-flag routing stuck in shadow/disabled mode under override config: " + "; ".join(ov_shadow),
                    {"mode": "config_override", "shadow_issues": ov_shadow, "fanout_caps": ov_caps},
                )
            else:
                l2 = _make_level(
                    "pass",
                    "Zero-flag routing clean under override config.",
                    {"mode": "config_override", "fanout_caps": ov_caps},
                )
    else:
        added_pkg = _ensure_import_path(package_root)
        added_repo = False if repo_root == package_root else _ensure_import_path(repo_root)
        try:
            probe_cases = (
                ("L1", "chief_of_staff"),
                ("L1", "architect"),
                ("L2", "builder"),
            )
            routed: dict[str, str] = {}
            demoted: list[str] = []
            routed_gears: dict[str, str] = {}
            existing_bus = sys.modules.get("scripts.org_bus")
            route_fn = getattr(existing_bus, "route_model_for_role", None) if existing_bus is not None else None

            if callable(route_fn):
                try:
                    sig_params = inspect.signature(route_fn).parameters
                except (TypeError, ValueError):
                    sig_params = {}
                has_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                )
                route_kwargs: dict[str, Any] = {"cwd": repo_root}
                if has_var_kw or "use_jev" in sig_params:
                    route_kwargs["use_jev"] = False
                if has_var_kw or "emit_ledger" in sig_params:
                    route_kwargs["emit_ledger"] = False
                for lvl, role in probe_cases:
                    model = str(route_fn(lvl, role, **route_kwargs) or "").strip()
                    routed[f"{lvl}:{role}"] = model
                    if lvl == "L1" and _is_low_tier_model(model):
                        gear_state = active_cfg.get("gear_state") if isinstance(active_cfg.get("gear_state"), dict) else {}
                        is_eco_helium = (
                            str(gear_state.get("default") or "").strip().lower() == "eco"
                            and model.lower().startswith("gemini-helium-")
                        )
                        if not is_eco_helium:
                            demoted.append(f"{lvl}:{role}->{model}")
                routing_source = "scripts.org_bus.route_model_for_role"
            else:
                from ..auto_transmission import select_transmission_gear_and_model

                for lvl, role in probe_cases:
                    decision = select_transmission_gear_and_model(
                        level=lvl.lower(),
                        role=role,
                        cfg=active_cfg,
                        cwd=repo_root,
                        use_jev=False,
                        emit_ledger=False,
                    )
                    model = str(getattr(decision, "selected_model", "") or "").strip()
                    gear_name = str(getattr(decision, "gear", "") or "").strip().lower()
                    routed[f"{lvl}:{role}"] = model
                    routed_gears[f"{lvl}:{role}"] = gear_name
                    if lvl == "L1" and _is_low_tier_model(model):
                        is_eco_helium = gear_name == "eco" and model.lower().startswith("gemini-helium-")
                        if not is_eco_helium:
                            demoted.append(f"{lvl}:{role}->{model}")
                routing_source = "fractalpus.auto_transmission.select_transmission_gear_and_model"

            if demoted:
                l2_verdict = "BYPASSED"
                l2 = _make_level(
                    "fail",
                    "Zero-flag routing demoted L1 role(s) below tier floor: " + ", ".join(demoted),
                    {"routed": routed, "gears": routed_gears, "demoted": demoted, "source": routing_source},
                )
            else:
                l2 = _make_level(
                    "pass",
                    "Zero-flag routing kept L1 roles above low tier (valid eco-gear Helium routing allowed).",
                    {"routed": routed, "gears": routed_gears, "source": routing_source},
                )
        except Exception as exc:  # noqa: BLE001
            l2_verdict = "HALF_WIRED"
            l2 = _make_level(
                "fail",
                f"Failed to execute zero-flag auto-transmission routing: {type(exc).__name__}: {exc}",
                {},
            )
        finally:
            if added_repo and str(repo_root) in sys.path:
                sys.path.remove(str(repo_root))
            if added_pkg and str(package_root) in sys.path:
                sys.path.remove(str(package_root))

    # L3: Downstream init config check.
    def _check_l3(res: dict[str, Any]) -> dict[str, Any]:
        gen = res.get("generated_config") or {}
        g_shadow, g_bypass, g_caps = _inspect_auto_transmission_cfg(gen, "init")
        if g_bypass or g_shadow:
            return _make_level(
                "fail",
                "Downstream init generated non-active/bypassed auto_transmission config: "
                + "; ".join(g_bypass + g_shadow),
                {"shadow_issues": g_shadow, "bypass_issues": g_bypass, "fanout_caps": g_caps},
            )
        return _make_level(
            "pass",
            "Downstream init generated active auto_transmission defaults.",
            {"fanout_caps": g_caps},
        )

    l3 = _l3_level_from_shared(init_res, _check_l3)

    # L4: Live receipts check.
    ops = repo_root / ".ops"
    receipt_candidates = (
        ops / "routing_ledger.jsonl",
        ops / "gear_state.json",
        ops / "jev_receipts.jsonl",
    )
    found = [p.name for p in receipt_candidates if _is_nonempty_file(p)]
    if found:
        l4 = _make_level("pass", f"Found routing receipt(s): {', '.join(found)}.", {"files": found})
    else:
        l4 = _make_level("missing", "No non-empty routing_ledger.jsonl / gear_state.json / jev_receipts.jsonl.", {"files": []})

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_verdict,
        l2_verdict=l2_verdict,
        l3_verdict="HALF_WIRED",
    )
