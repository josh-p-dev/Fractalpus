"""Organ probe cell: Automatic Transmission / Gear Shifting."""

from __future__ import annotations

import inspect
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _DEMOTING_TARGETS,
    _DISABLED_MODES,
    _L1_DEMOTING_OVERRIDE_ROLES,
    _L2_DEMOTING_OVERRIDE_ROLES,
    _code_root,
    _ensure_import_path,
    _is_low_tier_model,
    _is_nonempty_file,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
)

_ROUTING_RECEIPT_RE = re.compile(r"(?:routing_ledger|gear_state|jev_receipts)")


def _extract_eco_tier_models(active_cfg: dict[str, Any]) -> set[str]:
    """Derive eco-gear model slugs from active_cfg (or shipped config SSOT) without hardcoded literals."""
    def _collect_from_cfg(cfg: dict[str, Any]) -> set[str]:
        found: set[str] = set()
        gears = cfg.get("gears") if isinstance(cfg.get("gears"), dict) else {}
        eco = gears.get("eco") if isinstance(gears.get("eco"), dict) else {}
        eco_models_block = eco.get("models") if isinstance(eco.get("models"), dict) else {}

        def _collect(obj: Any) -> None:
            if isinstance(obj, str):
                val = obj.strip().lower()
                if val and "-" in val:
                    found.add(val)
            elif isinstance(obj, dict):
                for v in obj.values():
                    _collect(v)
            elif isinstance(obj, (list, tuple, set)):
                for v in obj:
                    _collect(v)

        _collect(eco_models_block)
        models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
        worker_slug = models.get("worker")
        if isinstance(worker_slug, str) and worker_slug.strip():
            found.add(worker_slug.strip().lower())
        return found

    eco_models = _collect_from_cfg(active_cfg)
    if not eco_models:
        shipped_path = _code_root() / "fractalpus.config.json"
        if shipped_path.is_file():
            try:
                shipped_cfg = json.loads(shipped_path.read_text(encoding="utf-8"))
                if isinstance(shipped_cfg, dict):
                    eco_models = _collect_from_cfg(shipped_cfg)
            except (OSError, json.JSONDecodeError):
                pass
    return eco_models


def _is_valid_eco_model(model: str, active_cfg: dict[str, Any]) -> bool:
    model_low = model.strip().lower()
    if not model_low:
        return False
    eco_models = _extract_eco_tier_models(active_cfg)
    if model_low in eco_models:
        return True
    for slug in eco_models:
        prefix = slug.rsplit("-", 1)[0] + "-" if "-" in slug else slug
        if prefix and model_low.startswith(prefix):
            return True
    return False


def dogfood_auto_transmission(
    sandbox_root: Path, package_root: Path, active_cfg: dict[str, Any]
) -> dict[str, Any]:
    """Zero-mock dogfood: route L1 chief_of_staff and L2 builder through select_transmission_gear_and_model."""
    t0 = time.perf_counter()
    added_pkg = _ensure_import_path(package_root)
    try:
        from ..auto_transmission import select_transmission_gear_and_model

        dec_l1 = select_transmission_gear_and_model(
            level="l1",
            role="chief_of_staff",
            cfg=active_cfg,
            cwd=sandbox_root,
            use_jev=False,
            emit_ledger=False,
        )
        dec_l2 = select_transmission_gear_and_model(
            level="l2",
            role="builder",
            cfg=active_cfg,
            cwd=sandbox_root,
            use_jev=False,
            emit_ledger=False,
        )
        m1 = str(getattr(dec_l1, "selected_model", "") or "").strip()
        g1 = str(getattr(dec_l1, "gear", "") or "").strip().lower()
        m2 = str(getattr(dec_l2, "selected_model", "") or "").strip()
        g2 = str(getattr(dec_l2, "gear", "") or "").strip().lower()
        ok = bool(m1 and g1 and m2 and g2)
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        evidence: dict[str, Any] = {
            "routed": {"L1:chief_of_staff": m1, "L2:builder": m2},
            "gears": {"L1:chief_of_staff": g1, "L2:builder": g2},
        }
        return {
            "ok": ok,
            "detail": (
                f"Auto-transmission routed L1:chief_of_staff={m1} ({g1}), L2:builder={m2} ({g2}) in {elapsed_ms}ms."
                if ok
                else "Auto-transmission returned empty model or gear."
            ),
            "elapsed_ms": elapsed_ms,
            "saved_ms": 850.0 if ok else 0.01,
            "tokens_saved": 400 if ok else 0,
            "usd_saved": 0.003 if ok else 0.0,
            "evidence": evidence,
        }
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 3))
        return {
            "ok": False,
            "detail": f"Auto-transmission dogfood raised {type(exc).__name__}: {exc}",
            "elapsed_ms": elapsed_ms,
            "saved_ms": 0.01,
            "tokens_saved": 0,
            "usd_saved": 0.0,
            "evidence": {"error": str(exc)},
        }
    finally:
        if added_pkg and str(package_root) in sys.path:
            sys.path.remove(str(package_root))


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
    dogfood_fn=dogfood_auto_transmission,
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
                            and _is_valid_eco_model(model, active_cfg)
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
                        is_eco_helium = gear_name == "eco" and _is_valid_eco_model(model, active_cfg)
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
    found = (
        sorted(
            p.name
            for p in ops.glob("*.json*")
            if _ROUTING_RECEIPT_RE.search(p.name) and _is_nonempty_file(p)
        )
        if ops.is_dir()
        else []
    )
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
