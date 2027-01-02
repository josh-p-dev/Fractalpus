"""Cellular CLI commands: ``fractalpus gear``, ``fractalpus models``, and ``fractalpus preset``."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec, register_command
from fractalpus.commands._shared import get_cli_module

BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_models_show",
    "_build_ban_check_config",
    "cmd_models_set",
    "cmd_preset",
    "_import_gear_shifting",
    "_resolve_gear_ledger_path",
    "cmd_gear_show",
    "cmd_gear_set",
    "cmd_gear_interview",
    "cmd_gear_apply_spec",
)


def _read_json_safe(cli: Any, path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = cli._read_json(path)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _detect_model_shadow_warnings(
    cli: Any,
    *,
    target: Path,
    updated_tiers: dict[str, str],
    effective_cfg: dict[str, Any],
    repo_dir: Path | None,
) -> list[str]:
    """Return explicit warnings when higher-precedence config/env/override layers shadow set model tiers."""
    warnings: list[str] = []
    target_resolved = target.resolve()
    role_overrides = cli._get_resolved_role_overrides(effective_cfg)
    higher_layers: list[tuple[str, dict[str, Any]]] = []

    if repo_dir is not None:
        for rel in (".ops/ORG_CONFIG.json", ".ops/fractalpus.json", ".ops/fractalpus.local.json"):
            cand = (repo_dir / rel).resolve()
            if cand != target_resolved and cand.is_file():
                higher_layers.append((str(cand), _read_json_safe(cli, cand)))

    env_cfg_raw = os.environ.get("FRACTALPUS_CONFIG", "").strip()
    if env_cfg_raw:
        env_cfg_path = Path(env_cfg_raw).expanduser().resolve()
        if env_cfg_path != target_resolved and env_cfg_path.is_file():
            higher_layers.append((f"$FRACTALPUS_CONFIG ({env_cfg_path})", _read_json_safe(cli, env_cfg_path)))

    for tier, new_val in updated_tiers.items():
        env_key = f"FRACTALPUS_MODEL_{tier.upper()}"
        env_val = os.environ.get(env_key, "").strip()
        if env_val and env_val != new_val:
            warnings.append(
                f"tier '{tier}' set to {new_val!r} is shadowed by env {env_key}={env_val!r}"
            )
        for label, layer_cfg in higher_layers:
            layer_models = layer_cfg.get("models")
            if isinstance(layer_models, dict):
                layer_val = layer_models.get(tier)
                if isinstance(layer_val, str) and layer_val.strip() and layer_val.strip() != new_val:
                    warnings.append(
                        f"tier '{tier}' set to {new_val!r} is shadowed by {label} ({layer_val.strip()!r})"
                    )
        if tier in role_overrides and role_overrides[tier] != new_val:
            warnings.append(
                f"tier '{tier}' set to {new_val!r} may be shadowed by role_overrides['{tier}']={role_overrides[tier]!r}"
            )
    return warnings


def _detect_gear_shadow_warnings(
    cli: Any,
    *,
    target: Path,
    to_gear: str,
    scope: str,
    effective_cfg: dict[str, Any],
    repo_dir: Path | None,
) -> list[str]:
    """Return explicit warnings when higher-precedence config or explicit models shadow a gear change."""
    warnings: list[str] = []
    target_resolved = target.resolve()
    if repo_dir is not None:
        for rel in (".ops/ORG_CONFIG.json", ".ops/fractalpus.json", ".ops/fractalpus.local.json"):
            cand = (repo_dir / rel).resolve()
            if cand != target_resolved and cand.is_file():
                layer_cfg = _read_json_safe(cli, cand)
                layer_gs = layer_cfg.get("gear_state")
                if isinstance(layer_gs, dict):
                    layer_g = str(layer_gs.get("active_gear") or layer_gs.get("default") or "").strip().lower()
                    if layer_g and layer_g != to_gear:
                        warnings.append(
                            f"gear '{to_gear}' is shadowed by {cand} gear_state ({layer_g!r})"
                        )
    env_cfg_raw = os.environ.get("FRACTALPUS_CONFIG", "").strip()
    if env_cfg_raw:
        env_cfg_path = Path(env_cfg_raw).expanduser().resolve()
        if env_cfg_path != target_resolved and env_cfg_path.is_file():
            layer_cfg = _read_json_safe(cli, env_cfg_path)
            layer_gs = layer_cfg.get("gear_state")
            if isinstance(layer_gs, dict):
                layer_g = str(layer_gs.get("active_gear") or layer_gs.get("default") or "").strip().lower()
                if layer_g and layer_g != to_gear:
                    warnings.append(
                        f"gear '{to_gear}' is shadowed by $FRACTALPUS_CONFIG ({layer_g!r})"
                    )
    gs_cfg = effective_cfg.get("gear_state") if isinstance(effective_cfg.get("gear_state"), dict) else {}
    scopes = gs_cfg.get("scopes") if isinstance(gs_cfg.get("scopes"), dict) else {}
    if scope == "org" and scopes:
        active_scoped = [
            f"{k}={v.get('gear') if isinstance(v, dict) else v}"
            for k, v in scopes.items()
        ]
        if active_scoped:
            warnings.append(
                f"org gear '{to_gear}' may be shadowed by scoped override(s): {', '.join(active_scoped)}"
            )
    return warnings


def cmd_models_show(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    cfg_path = Path(args.config).expanduser().resolve() if args.config else None
    cfg = cli._load_effective_config(repo_dir=repo_dir, config_path=cfg_path)
    plugin_root = cli.find_plugin_root()
    config_loader_mod = cli._load_script_module("config_loader", plugin_root=plugin_root)
    resolve_gear_models_fn = (
        getattr(config_loader_mod, "resolve_active_gear_models", None)
        if config_loader_mod is not None
        else None
    )
    resolve_model_fn = (
        getattr(config_loader_mod, "resolve_model", None)
        if config_loader_mod is not None
        else None
    )
    resolve_alias_fn = (
        getattr(config_loader_mod, "resolve_model_alias", None)
        if config_loader_mod is not None
        else None
    )
    explicit_models = cli._get_models_dict(cfg)
    base_models = cli._get_models_dict(cli._load_base_config(plugin_root))
    active_gear = ""
    gear_scope = ""
    gear_models: dict[str, str] = {}
    if callable(resolve_gear_models_fn):
        gear_info = resolve_gear_models_fn(repo_dir, cfg=cfg, plugin_root=plugin_root)
        if isinstance(gear_info, dict):
            active_gear = str(gear_info.get("gear") or "").strip().lower()
            gear_scope = str(gear_info.get("scope") or "").strip()
            raw_gm = gear_info.get("models")
            if isinstance(raw_gm, dict):
                gear_models = {
                    k: v.strip()
                    for k, v in raw_gm.items()
                    if isinstance(v, str) and v.strip()
                }

    ordered_tiers = list(dict.fromkeys([*gear_models.keys(), *explicit_models.keys()]))
    merged: dict[str, str] = {}
    tier_sources: dict[str, str] = {}
    shadow_warnings: list[str] = []
    for tier in ordered_tiers:
        exp_val = explicit_models.get(tier, "")
        exp_clean = exp_val.strip() if isinstance(exp_val, str) else ""
        base_val = base_models.get(tier, "")
        base_clean = base_val.strip() if isinstance(base_val, str) else ""
        gear_val = gear_models.get(tier, "")
        is_explicit_override = bool(exp_clean) and exp_clean != base_clean

        if is_explicit_override:
            if callable(resolve_model_fn):
                try:
                    resolved_val = str(resolve_model_fn(tier, cfg=cfg)).strip()
                except ValueError:
                    resolved_val = (
                        str(resolve_alias_fn(exp_clean, cfg)).strip()
                        if callable(resolve_alias_fn)
                        else exp_clean
                    )
            else:
                resolved_val = (
                    str(resolve_alias_fn(exp_clean, cfg)).strip()
                    if callable(resolve_alias_fn)
                    else exp_clean
                )
            merged[tier] = resolved_val
            tier_sources[tier] = "explicit_config"
            if gear_val and gear_val != resolved_val:
                shadow_warnings.append(
                    f"tier '{tier}': explicit config {resolved_val!r} shadows active gear '{active_gear}' ({gear_val!r})"
                )
        elif gear_val:
            resolved_gear_val = (
                str(resolve_alias_fn(gear_val, cfg)).strip()
                if callable(resolve_alias_fn)
                else gear_val
            )
            merged[tier] = resolved_gear_val
            tier_sources[tier] = f"active_gear:{active_gear}" if active_gear else "active_gear"
        elif exp_clean:
            merged[tier] = (
                str(resolve_alias_fn(exp_clean, cfg)).strip()
                if callable(resolve_alias_fn)
                else exp_clean
            )
            tier_sources[tier] = "base_config"

    models = cli._with_l3_model_defaults(merged)
    for tier in models:
        tier_sources.setdefault(tier, "default_fallback")
    role_overrides = cli._get_resolved_role_overrides(cfg)
    banned = cli._get_banned_list(cfg)
    if args.json:
        print(
            json.dumps(
                {
                    "models": models,
                    "active_gear": active_gear,
                    "gear_scope": gear_scope,
                    "tier_sources": tier_sources,
                    "shadow_warnings": shadow_warnings,
                    "role_overrides": role_overrides,
                    "banned_models": cfg.get("banned_models", {}),
                },
                indent=2,
            )
        )
        return 0
    header = "Effective Fractalpus model tiers"
    if active_gear:
        header += f" (active_gear={active_gear}, scope={gear_scope or 'org'})"
    print(f"{header}:")
    for tier, model in models.items():
        src = tier_sources.get(tier, "")
        suffix = f"  [{src}]" if src else ""
        print(f"  {tier:18s}: {model}{suffix}")
    print(f"  {'banned':18s}: {', '.join(banned) if banned else '(none)'}")
    if role_overrides:
        print("Role overrides:")
        for role, model in role_overrides.items():
            print(f"  {role:18s}-> {model}")
    else:
        print("Role overrides: (none)")
    for warn in shadow_warnings:
        print(f"warning: {warn}")
    return 0


def _build_ban_check_config(
    plugin_root: Path,
    target_cfg: dict[str, Any],
    *,
    target_path: Path | None = None,
    include_effective: bool = True,
) -> dict[str, Any]:
    """Union plugin, user, optional effective, target, and env banned-model lists."""
    cli = get_cli_module()
    ban_sources: list[Any] = [
        cli._load_base_config(plugin_root).get("banned_models"),
    ]
    user_cfg_env = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    user_cfg_path = (
        Path(user_cfg_env).expanduser()
        if user_cfg_env
        else (Path.home() / ".config" / "fractalpus" / "config.json")
    )
    if user_cfg_path.is_file():
        try:
            ban_sources.append(cli._read_json(user_cfg_path).get("banned_models"))
        except Exception:  # noqa: BLE001, S110
            pass
    if include_effective and target_path is not None:
        inferred_repo = target_path.parent.parent if target_path.parent.name == ".ops" else target_path.parent
        eff_cfg = cli._load_effective_config(
            repo_dir=inferred_repo,
            config_path=target_path if target_path.is_file() else None,
        )
        ban_sources.append(eff_cfg.get("banned_models"))
    ban_sources.append(target_cfg.get("banned_models"))
    env_bans = cli._get_env_banned_substrings()
    if env_bans:
        ban_sources.append({"universal_substrings": env_bans})
    return {"banned_models": cli._merge_banned_models(*ban_sources)}


def cmd_models_set(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    target = cli._resolve_writable_or_error(config_arg=args.config, repo_arg=args.repo)
    if target is None:
        return 2
    plugin_root = cli.find_plugin_root()
    if target.is_file():
        cfg = cli._read_json(target)
    else:
        cfg = cli._load_base_config(plugin_root)

    models_key = "models" if isinstance(cfg.get("models"), dict) or "model_tiers" not in cfg else "model_tiers"
    models = dict(cfg.get(models_key) or {})

    changed = False
    bm_raw = cfg.get("banned_models")
    if args.clear_bans:
        if isinstance(bm_raw, dict):
            bm_new = dict(bm_raw)
            bm_new["universal_substrings"] = []
            cfg["banned_models"] = bm_new
        else:
            cfg["banned_models"] = {"universal_substrings": [], "child_only_substrings": []}
        changed = True
    if args.ban:
        new_bans: list[str] = []
        for entry in args.ban:
            for item in entry.split(","):
                cleaned = item.strip()
                if cleaned and cleaned not in new_bans:
                    new_bans.append(cleaned)
        ban_mode = getattr(args, "ban_mode", None) or "replace"
        if ban_mode == "merge" and isinstance(cfg.get("banned_models"), dict):
            existing_u = [
                str(x).strip()
                for x in (cfg["banned_models"].get("universal_substrings") or [])
                if str(x).strip()
            ]
            merged_u = list(existing_u)
            for item in new_bans:
                if item not in merged_u:
                    merged_u.append(item)
            bm_new = dict(cfg["banned_models"])
            bm_new["universal_substrings"] = merged_u
            cfg["banned_models"] = bm_new
        elif isinstance(bm_raw, dict):
            bm_new = dict(bm_raw)
            bm_new["universal_substrings"] = new_bans
            cfg["banned_models"] = bm_new
        else:
            cfg["banned_models"] = {"universal_substrings": new_bans, "child_only_substrings": []}
        changed = True
    unban_raw = getattr(args, "unban", None)
    if unban_raw:
        to_remove: set[str] = set()
        for entry in unban_raw:
            for item in entry.split(","):
                cleaned = item.strip().lower()
                if cleaned:
                    to_remove.add(cleaned)
        if to_remove:
            cur_bm = cfg.get("banned_models")
            if isinstance(cur_bm, dict):
                bm_new = dict(cur_bm)
                for key in ("universal_substrings", "child_only_substrings"):
                    vals = bm_new.get(key)
                    if isinstance(vals, list):
                        bm_new[key] = [v for v in vals if str(v).strip().lower() not in to_remove]
                cfg["banned_models"] = bm_new
            changed = True

    # P1-A4: Always union plugin/user/env bans with target config bans so partial repo dicts
    # cannot wipe global or FRACTALPUS_BANNED_MODELS bans.
    ban_check_cfg = _build_ban_check_config(
        plugin_root,
        cfg,
        target_path=target,
        include_effective=not bool(args.clear_bans),
    )
    config_loader_mod = cli._load_script_module("config_loader", plugin_root=plugin_root)
    is_model_banned_fn = getattr(config_loader_mod, "is_model_banned", None) if config_loader_mod is not None else None

    updated_tiers: dict[str, str] = {}
    for cli_attr, cfg_key in cli._MODEL_KEY_MAP.items():
        val = getattr(args, cli_attr, None)
        if val is not None:
            cleaned = val.strip()
            if not cleaned:
                print(
                    f"error: --{cli_attr.replace('_', '-')} must be a non-empty model string",
                    file=sys.stderr,
                )
                return 2
            allow_l0 = cfg_key in ("l0", "peer_sniper")
            if callable(is_model_banned_fn):
                res = is_model_banned_fn(cleaned, allow_l0=allow_l0, cfg=ban_check_cfg)
                if isinstance(res, tuple):
                    banned, hit = bool(res[0]), res[1]
                else:
                    banned, hit = bool(res), None
                if banned:
                    if hit is not None:
                        print(
                            f"error: model {cleaned!r} for tier '{cfg_key}' matches banned substring {hit!r}",
                            file=sys.stderr,
                        )
                    else:
                        print(
                            f"error: model {cleaned!r} for tier '{cfg_key}' is banned by effective config",
                            file=sys.stderr,
                        )
                    return 1
            else:
                hit = cli._find_banned_substring(cleaned, ban_check_cfg, allow_l0=allow_l0)
                if hit is not None:
                    print(
                        f"error: model {cleaned!r} for tier '{cfg_key}' matches banned substring {hit!r}",
                        file=sys.stderr,
                    )
                    return 1
            models[cfg_key] = cleaned
            updated_tiers[cfg_key] = cleaned
            changed = True
    cfg[models_key] = models

    if not changed:
        print(
            "error: specify at least one tier flag (--l0/--l1/--l2/--l3/--l3-subagent/--worker/--subagent/--peer-sniper) or --ban/--clear-bans",
            file=sys.stderr,
        )
        return 2

    cli._atomic_write_json(target, cfg)
    print(f"updated {target}")
    for tier, model in cfg[models_key].items():
        if isinstance(model, str):
            print(f"  {tier:18s}: {model}")
    banned = cli._get_banned_list(cfg)
    print(f"  {'banned':18s}: {', '.join(banned) if banned else '(none)'}")
    inferred_repo = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    eff_cfg = cli._load_effective_config(repo_dir=inferred_repo, config_path=None)
    for warn in _detect_model_shadow_warnings(
        cli,
        target=target,
        updated_tiers=updated_tiers,
        effective_cfg=eff_cfg,
        repo_dir=inferred_repo,
    ):
        print(f"warning: {warn}", file=sys.stderr)
    return 0


def cmd_preset(args: argparse.Namespace) -> int:
    cli = get_cli_module()
    plugin_root = cli.find_plugin_root()
    if args.list or not args.name:
        presets = cli._list_presets(plugin_root)
        if not presets:
            print(f"No presets found in {plugin_root / 'examples'}")
            return 0
        print("Available presets:")
        for p in presets:
            label = p.stem
            if label.startswith("preset-"):
                short = label[len("preset-") :]
                print(f"  - {short} ({p.name})")
            else:
                print(f"  - {label} ({p.name})")
        return 0

    preset_path = cli._resolve_preset_path(plugin_root, args.name)
    target = cli._resolve_writable_or_error(config_arg=args.config, repo_arg=args.repo)
    if target is None:
        return 2
    preset_data = cli._read_json(preset_path)
    base = cli._read_json(target) if target.is_file() else cli._load_base_config(plugin_root)
    merged = cli._deep_merge(base, preset_data)
    preset_label = preset_path.stem
    merged["preset"] = preset_label.removeprefix("preset-")
    ban_check_cfg = _build_ban_check_config(
        plugin_root,
        merged,
        target_path=target,
        include_effective=True,
    )
    # Honor an explicit preset-level child_only_substrings override (e.g. frontier-heavy)
    # while ALWAYS enforcing unioned universal bans across plugin/user/target/env layers.
    preset_bm = preset_data.get("banned_models")
    if isinstance(preset_bm, dict) and isinstance(preset_bm.get("child_only_substrings"), list):
        bm_override = dict(ban_check_cfg["banned_models"])
        bm_override["child_only_substrings"] = [
            str(s).strip() for s in preset_bm["child_only_substrings"] if str(s).strip()
        ]
        ban_check_cfg = {"banned_models": bm_override}
    for tier, model in cli._get_models_dict(merged).items():
        if tier in cli._MODEL_KEY_MAP or tier in ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper"):
            allow_l0 = tier in ("l0", "peer_sniper")
            hit = cli._find_banned_substring(model, ban_check_cfg, allow_l0=allow_l0)
            if hit is not None:
                print(
                    f"error: preset {preset_path.name} sets model {model!r} for tier '{tier}' matching banned substring {hit!r}",
                    file=sys.stderr,
                )
                return 1
    cli._atomic_write_json(target, merged)
    print(f"applied preset {preset_path.name} -> {target}")
    models = cli._get_models_dict(merged)
    for tier, model in models.items():
        print(f"  {tier:12s}: {model}")
    return 0


def _import_gear_shifting() -> Any:
    """Import ``scripts/gear_shifting.py`` via sibling loader without mutating ``sys.path``."""
    cli = get_cli_module()
    mod = cli._load_script_module("gear_shifting")
    if mod is None:
        raise ImportError("Could not load scripts/gear_shifting.py")
    return mod


def _resolve_gear_ledger_path(repo_arg: str | None, target: Path, cfg: dict[str, Any]) -> Path:
    ar = cfg.get("adaptive_routing")
    rel = ".ops/routing_ledger.jsonl"
    if isinstance(ar, dict) and ar.get("ledger_path"):
        rel = str(ar["ledger_path"])
    base_dir = Path(repo_arg).resolve() if repo_arg else (
        target.parent.parent if target.parent.name == ".ops" else target.parent
    )
    p = Path(rel)
    return p if p.is_absolute() else (base_dir / p)


def cmd_gear_show(args: argparse.Namespace) -> int:
    """Show the active transmission gear, envelope, and safe model buckets."""
    from fractalpus.skill_prefs.model_gearing_interview import (
        resolve_canonical_active_gear,
    )

    cli = get_cli_module()
    gs = _import_gear_shifting()
    target = cli._resolve_target_config_path(
        config_arg=args.config,
        repo_arg=args.repo,
        create_if_missing=False,
    )
    cfg = cli._load_effective_config(
        repo_dir=Path(args.repo).resolve() if args.repo else None,
        config_path=target if target.is_file() else None,
    )
    scope = gs.normalize_scope(args.scope)
    slot = epic = path = None
    if scope.startswith("slot:"):
        slot = scope.split(":", 1)[1]
    elif scope.startswith("epic:"):
        epic = scope.split(":", 1)[1]
    elif scope.startswith("path:"):
        path = scope.split(":", 1)[1]
    resolved = resolve_canonical_active_gear(cfg, gs_mod=gs, slot=slot, epic=epic, path=path)
    if args.json:
        print(json.dumps(resolved, indent=2, sort_keys=True))
        return 0
    print(f"gear: {resolved['gear']} (scope={resolved['scope']}, envelope=[{resolved['min_gear']}, {resolved['max_gear']}])")
    print(f"reason: {resolved['reason']}")
    if resolved.get("rationale"):
        print(f"rationale: {resolved['rationale']}")
    for tier, models in resolved["models"].items():
        print(f"  {tier:12s}: {', '.join(models) if models else '(none allowed)'}")
    if resolved.get("dropped_banned"):
        print(f"banned_dropped: {json.dumps(resolved['dropped_banned'], sort_keys=True)}")
    if resolved.get("fallback_reason"):
        print(f"fallback_reason: {json.dumps(resolved['fallback_reason'], sort_keys=True)}")
    return 0


def cmd_gear_set(args: argparse.Namespace) -> int:
    """Set the transmission gear and/or ``[min_gear, max_gear]`` envelope."""
    cli = get_cli_module()
    gs = _import_gear_shifting()
    plugin_root = cli.find_plugin_root()
    target = cli._resolve_writable_or_error(
        config_arg=args.config,
        repo_arg=args.repo,
        emit_json=bool(getattr(args, "json", False)),
    )
    if target is None:
        return 2
    cfg = cli._read_json(target) if target.is_file() else cli._load_base_config(plugin_root)
    effective_cfg = cli._load_effective_config(
        repo_dir=Path(args.repo).resolve() if args.repo else None,
        config_path=target if target.is_file() else None,
    )
    validate_fn = getattr(gs, "validate_gear_name", None)
    if callable(validate_fn):
        for g_name in (args.gear, args.min_gear, args.max_gear):
            if g_name is None:
                continue
            try:
                try:
                    validate_fn(g_name, cfg=effective_cfg)
                except TypeError:
                    validate_fn(g_name)
            except ValueError as exc:
                return _emit_gear_error(
                    str(exc),
                    emit_json=bool(getattr(args, "json", False)),
                    code=2,
                )
    ledger_path = _resolve_gear_ledger_path(args.repo, target, cfg)
    try:
        receipt = gs.apply_gear_set(
            cfg,
            gear=args.gear,
            scope=args.scope,
            min_gear=args.min_gear,
            max_gear=args.max_gear,
            override=bool(args.override),
            actor_slot="human" if args.override else "cli",
            reason="explicit human override" if args.override else "cli gear set",
            ledger_path=ledger_path,
        )
    except ValueError as exc:
        return _emit_gear_error(
            str(exc),
            emit_json=bool(getattr(args, "json", False)),
            code=2,
        )
    cli._atomic_write_json(target, cfg)
    inferred_repo = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    shadow_warnings = _detect_gear_shadow_warnings(
        cli,
        target=target,
        to_gear=str(receipt["to_gear"]),
        scope=str(receipt["scope"]),
        effective_cfg=effective_cfg,
        repo_dir=inferred_repo,
    )
    if shadow_warnings:
        receipt["shadow_warnings"] = shadow_warnings
    if args.json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
        for warn in shadow_warnings:
            print(f"warning: {warn}", file=sys.stderr)
        return 0
    print(
        f"set gear {receipt['to_gear']} for scope={receipt['scope']} "
        f"(from={receipt['from_gear']}, envelope=[{receipt['min_gear']}, {receipt['max_gear']}], "
        f"override={receipt['override']}, clamped={receipt['clamped']}) -> {target}"
    )
    for warn in shadow_warnings:
        print(f"warning: {warn}", file=sys.stderr)
    return 0


def _emit_gear_error(
    message: str,
    *,
    emit_json: bool,
    code: int,
    to_stderr: bool = False,
) -> int:
    if emit_json:
        stream = sys.stderr if to_stderr else sys.stdout
        print(json.dumps({"ok": False, "error": message, "applied": False}, indent=2), file=stream)
    else:
        print(f"error: {message}", file=sys.stderr)
    return code


def _load_json_payload(
    *,
    json_str: str | None,
    file_path: str | None,
    label: str,
) -> dict[str, Any]:
    raw_text: str | None = None
    if json_str is not None:
        if json_str.startswith("@"):
            ref = json_str[1:]
            if ref == "-":
                raw_text = sys.stdin.read().lstrip("\ufeff")
            else:
                p = Path(ref).expanduser()
                if not p.is_file():
                    raise ValueError(f"{label} file not found: {p}")
                raw_text = p.read_text(encoding="utf-8-sig")
        else:
            raw_text = json_str
    elif file_path is not None:
        if file_path == "-":
            raw_text = sys.stdin.read().lstrip("\ufeff")
        else:
            p = Path(file_path).expanduser()
            if not p.is_file():
                raise ValueError(f"{label} file not found: {p}")
            raw_text = p.read_text(encoding="utf-8-sig")
    if raw_text is None:
        raise ValueError(f"missing {label}: pass --{label}-file, --{label} @<path>, or --{label}-json")
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise TypeError(f"{label} must be a JSON object")
    return parsed


def _resolve_apply_spec_target(
    *,
    scope: str,
    config_arg: str | None,
    repo_dir: Path,
    plugin_root: Path,
    emit_json: bool,
) -> Path | None:
    cli = get_cli_module()
    if config_arg:
        return cli._resolve_writable_or_error(
            config_arg=config_arg,
            repo_arg=str(repo_dir),
            emit_json=emit_json,
        )
    if scope == "global":
        user_env = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
        target = (
            Path(user_env).expanduser().resolve()
            if user_env
            else (Path.home() / ".config" / "fractalpus" / "config.json").resolve()
        )
        try:
            target.relative_to(plugin_root.resolve())
        except ValueError:
            return target
        _emit_gear_error(
            f"refusing to write global config inside plugin root: {target}",
            emit_json=emit_json,
            code=2,
        )
        return None
    return cli._resolve_writable_or_error(
        config_arg=None,
        repo_arg=str(repo_dir),
        emit_json=emit_json,
    )


def _refresh_agents_md_tiers(repo_dir: Path, models: dict[str, str]) -> bool:
    agents_md = repo_dir / "AGENTS.md"
    if not agents_md.is_file():
        return False
    start_marker = "<!-- FRACTALPUS:MANAGED:START -->"
    end_marker = "<!-- FRACTALPUS:MANAGED:END -->"
    raw = agents_md.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    s_idx = raw.find(start_marker)
    e_idx = raw.find(end_marker)
    if s_idx == -1 or e_idx == -1 or e_idx <= s_idx:
        return False
    block_start = s_idx + len(start_marker)
    prefix = raw[:block_start]
    managed_block = raw[block_start:e_idx]
    suffix = raw[e_idx:]

    tier_updates = (
        ("L0", models.get("l0")),
        ("L1", models.get("l1")),
        ("L2", models.get("l2")),
        ("Workers", models.get("worker")),
    )
    updated_block = managed_block
    changed = False
    for label, model_val in tier_updates:
        if not isinstance(model_val, str) or not model_val.strip():
            continue
        pattern = re.compile(rf"(?m)^(- \*\*{re.escape(label)} \()[^)]*(\)(?:\*\*:\s*|:\*\*\s*))")
        new_block, count = pattern.subn(rf"\g<1>{model_val.strip()}\g<2>", updated_block, count=1)
        if count and new_block != updated_block:
            updated_block = new_block
            changed = True

    if not changed:
        return False

    new_content = prefix + updated_block + suffix
    fd, tmp_name = tempfile.mkstemp(prefix=".AGENTS.", suffix=".tmp", dir=str(agents_md.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(new_content)
        os.replace(tmp_name, agents_md)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return True


def cmd_gear_interview(args: argparse.Namespace) -> int:
    """Emit emergent model-gearing interview rounds or a compiled execution spec."""
    from fractalpus.skill_prefs.emergent_interview import (
        inspect_project_context,
        render_ask_question_payload,
    )
    from fractalpus.skill_prefs.model_gearing_interview import (
        build_model_gearing_execution_spec,
        generate_model_gearing_interview,
    )

    emit_json = bool(getattr(args, "json", False))
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    cfg_path = Path(args.config).expanduser().resolve() if args.config else None
    hub_dir = getattr(args, "hub_dir", None)

    answers: dict[str, Any] = {}
    answers_inline = getattr(args, "answers", None)
    if answers_inline is None:
        answers_inline = getattr(args, "answers_json", None)
    answers_file = getattr(args, "answers_file", None)
    if answers_inline is not None or answers_file is not None:
        try:
            answers = _load_json_payload(
                json_str=answers_inline,
                file_path=answers_file,
                label="answers",
            )
        except (ValueError, TypeError, json.JSONDecodeError, OSError) as exc:
            return _emit_gear_error(str(exc), emit_json=emit_json, code=2)

    context = inspect_project_context(repo_dir)
    if getattr(args, "build_spec", False):
        spec = build_model_gearing_execution_spec(
            context,
            answers,
            repo_root=repo_dir,
            config_path=cfg_path,
            hub_dir=hub_dir,
        )
        if emit_json:
            print(json.dumps(spec, indent=2))
        else:
            print(spec["summary_text"])
        return 0

    plan = generate_model_gearing_interview(
        context,
        prior_answers=answers or None,
        repo_root=repo_dir,
        config_path=cfg_path,
        hub_dir=hub_dir,
    )
    round_sel = str(getattr(args, "round", "all") or "all").strip().lower()
    if round_sel in ("1", "2"):
        target_num = int(round_sel)
        selected_rounds = [r for r in plan.rounds if r.round_number == target_num]
    else:
        selected_rounds = list(plan.rounds)

    if getattr(args, "ask_question_payload", False):
        payload: list[dict[str, Any]] = []
        for rnd in selected_rounds:
            payload.extend(render_ask_question_payload(rnd))
        if emit_json:
            print(json.dumps({"skill_name": plan.skill_name, "round": round_sel, "questions": payload}, indent=2))
        else:
            for item in payload:
                print(f"- {item['question']}")
                for opt in item["options"]:
                    print(f"    * {opt}")
        return 0

    if emit_json:
        out = plan.to_dict()
        if round_sel in ("1", "2"):
            out["rounds"] = [r.to_dict() for r in selected_rounds]
        print(json.dumps(out, indent=2))
        return 0

    for rnd in selected_rounds:
        print(f"Round {rnd.round_number}: {rnd.title}")
        for q in rnd.questions:
            print(f"  [{q.key}] {q.question}")
            for opt in q.options:
                print(f"    - {opt}")
    return 0


def _prepare_target_gearing_update(
    *,
    cli: Any,
    gs: Any,
    plugin_root: Path,
    repo_dir: Path,
    target: Path,
    scope: str,
    spec: dict[str, Any],
    model_tier_keys: tuple[str, ...],
    compute_diff_lines_fn: Any,
    render_diff_fn: Any,
    dry_run: bool,
) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
    """Build and fail-closed validate a single repo's config update without writing."""
    effective_cfg = cli._load_effective_config(
        repo_dir=repo_dir if scope in ("repo", "all_enrolled") else None,
        config_path=target if target.is_file() else None,
    )
    cfg = cli._read_json(target) if target.is_file() else cli._load_base_config(plugin_root)

    from fractalpus.skill_prefs.model_gearing_interview import (
        resolve_canonical_active_gear,
    )

    before_models = cli._with_l3_model_defaults(cli._get_models_dict(effective_cfg))
    before_gs_raw = effective_cfg.get("gear_state") if isinstance(effective_cfg.get("gear_state"), dict) else {}
    before_canonical = resolve_canonical_active_gear(effective_cfg, gs_mod=gs)
    before_active = str(before_canonical.get("active_gear") or before_canonical.get("gear") or "cruise")
    before_gs = {
        "auto_transmission": bool(before_gs_raw.get("auto_transmission", True)),
        "default": before_active,
        "active_gear": before_active,
        "min_gear": str(before_canonical.get("min_gear") or before_gs_raw.get("min_gear") or "eco"),
        "max_gear": str(before_canonical.get("max_gear") or before_gs_raw.get("max_gear") or "overdrive"),
    }
    before_bm = cli._merge_banned_models(effective_cfg.get("banned_models"))

    # Merge banned_models updates into target cfg
    bm_spec = spec.get("banned_models")
    if isinstance(bm_spec, dict):
        mode = str(bm_spec.get("mode") or "keep").strip().lower()
        add_u = [str(s).strip() for s in (bm_spec.get("add_universal") or []) if str(s).strip()]
        rem_u = {str(s).strip().lower() for s in (bm_spec.get("remove_universal") or []) if str(s).strip()}
        cur_bm = cfg.get("banned_models") if isinstance(cfg.get("banned_models"), dict) else {}
        cur_univ = [str(s).strip() for s in (cur_bm.get("universal_substrings") or []) if str(s).strip()]
        cur_child = [str(s).strip() for s in (cur_bm.get("child_only_substrings") or []) if str(s).strip()]
        if mode == "replace":
            new_univ = list(add_u)
            bm_new = dict(cur_bm)
            bm_new["universal_substrings"] = new_univ
            bm_new["child_only_substrings"] = cur_child
            cfg["banned_models"] = bm_new
        elif mode == "merge" or add_u or rem_u:
            new_univ = [s for s in cur_univ if s.lower() not in rem_u]
            seen = {s.lower() for s in new_univ}
            for item in add_u:
                if item.lower() not in seen:
                    seen.add(item.lower())
                    new_univ.append(item)
            bm_new = dict(cur_bm)
            bm_new["universal_substrings"] = new_univ
            bm_new["child_only_substrings"] = cur_child
            cfg["banned_models"] = bm_new

    # Merge gear_state updates and validate envelope ordering
    gs_spec = spec.get("gear_state")
    if gs_spec is not None and not isinstance(gs_spec, dict):
        return None, (2, "spec.gear_state must be a JSON object")
    cur_gs = dict(cfg.get("gear_state")) if isinstance(cfg.get("gear_state"), dict) else {}
    if isinstance(gs_spec, dict):
        if "auto_transmission" in gs_spec:
            raw_at = gs_spec["auto_transmission"]
            if isinstance(raw_at, bool):
                cur_gs["auto_transmission"] = raw_at
            elif isinstance(raw_at, str) and raw_at.strip().lower() in {"true", "1", "yes", "on"}:
                cur_gs["auto_transmission"] = True
            elif isinstance(raw_at, str) and raw_at.strip().lower() in {"false", "0", "no", "off"}:
                cur_gs["auto_transmission"] = False
            else:
                return None, (
                    2,
                    f"spec.gear_state.auto_transmission must be a boolean, got {raw_at!r}",
                )
        for g_key in ("default", "active_gear", "min_gear", "max_gear"):
            if g_key in gs_spec and gs_spec[g_key] is not None:
                cur_gs[g_key] = str(gs_spec[g_key]).strip().lower()
        if "active_gear" in gs_spec and "default" not in gs_spec:
            cur_gs["default"] = cur_gs["active_gear"]
        elif "default" in gs_spec and "active_gear" not in gs_spec:
            cur_gs["active_gear"] = cur_gs["default"]
    cfg["gear_state"] = cur_gs

    validate_fn = getattr(gs, "validate_gear_name", None)
    val_cfg = cli._deep_merge(effective_cfg, {"gear_state": cur_gs})
    for g_key in ("default", "active_gear", "min_gear", "max_gear"):
        g_val = cur_gs.get(g_key)
        if g_val is None:
            continue
        if callable(validate_fn):
            try:
                try:
                    validate_fn(str(g_val), cfg=val_cfg)
                except TypeError:
                    validate_fn(str(g_val))
            except ValueError as exc:
                return None, (2, str(exc))
    min_g = str(cur_gs.get("min_gear") or "eco")
    max_g = str(cur_gs.get("max_gear") or "overdrive")
    active_g = str(cur_gs.get("active_gear") or cur_gs.get("default") or "cruise")
    try:
        try:
            gs.clamp_gear(active_g, min_gear=min_g, max_gear=max_g, cfg=val_cfg)
        except TypeError:
            gs.clamp_gear(active_g, min_gear=min_g, max_gear=max_g)
    except ValueError as exc:
        return None, (2, str(exc))

    # Merge models updates
    models_spec = spec.get("models")
    if models_spec is not None and not isinstance(models_spec, dict):
        return None, (2, "spec.models must be a JSON object")
    models_key = "models" if isinstance(cfg.get("models"), dict) or "model_tiers" not in cfg else "model_tiers"
    cur_models = dict(cfg.get(models_key) or {})
    if isinstance(models_spec, dict):
        for tier in model_tier_keys:
            if tier in models_spec and models_spec[tier] is not None:
                cleaned = str(models_spec[tier]).strip()
                if not cleaned:
                    return None, (2, f"spec.models.{tier} must be a non-empty model string")
                cur_models[tier] = cleaned
    cfg[models_key] = cur_models

    # Fail-closed banned-model validation across EVERY tier (both --dry-run and apply!)
    ban_check_cfg = _build_ban_check_config(
        plugin_root,
        cfg,
        target_path=target,
        include_effective=True,
    )
    config_loader_mod = cli._load_script_module("config_loader", plugin_root=plugin_root)
    is_model_banned_fn = (
        getattr(config_loader_mod, "is_model_banned", None)
        if config_loader_mod is not None
        else None
    )
    for tier in model_tier_keys:
        val = cur_models.get(tier)
        if not isinstance(val, str) or not val.strip():
            continue
        cleaned = val.strip()
        allow_l0 = tier in ("l0", "peer_sniper")
        if callable(is_model_banned_fn):
            res = is_model_banned_fn(cleaned, allow_l0=allow_l0, cfg=ban_check_cfg)
            banned, hit = (bool(res[0]), res[1]) if isinstance(res, tuple) else (bool(res), None)
            if banned:
                msg = (
                    f"model {cleaned!r} for tier '{tier}' matches banned substring {hit!r}"
                    if hit is not None
                    else f"model {cleaned!r} for tier '{tier}' is banned by effective config"
                )
                return None, (1, msg)
        else:
            hit = cli._find_banned_substring(cleaned, ban_check_cfg, allow_l0=allow_l0)
            if hit is not None:
                return None, (1, f"model {cleaned!r} for tier '{tier}' matches banned substring {hit!r}")

    after_models = cli._with_l3_model_defaults(cli._get_models_dict(cfg))
    after_gs = {
        "auto_transmission": bool(cur_gs.get("auto_transmission", True)),
        "default": str(cur_gs.get("default") or active_g),
        "active_gear": active_g,
        "min_gear": min_g,
        "max_gear": max_g,
    }
    after_bm = cli._merge_banned_models(cfg.get("banned_models"))
    before_snap = {"models": before_models, "gear_state": before_gs, "banned_models": before_bm}
    after_snap = {"models": after_models, "gear_state": after_gs, "banned_models": after_bm}

    diff_lines = compute_diff_lines_fn(before_snap, after_snap)
    summary_text = render_diff_fn(
        before_snap,
        after_snap,
        target_path=target,
        scope=scope,
        dry_run=dry_run,
    )
    return {
        "repo_dir": repo_dir,
        "repo_name": repo_dir.name,
        "target": target,
        "cfg": cfg,
        "before": before_snap,
        "after": after_snap,
        "after_models": after_models,
        "diff_lines": diff_lines,
        "summary_text": summary_text,
    }, None


def _resolve_enrolled_target_repos(
    *,
    hub_dir: str | None,
    explicit_repo: str | None,
    target_repos: list[str] | None,
) -> list[Path]:
    """Resolve deduplicated existing target repo directories for ``all_enrolled`` scope."""
    entries: list[dict[str, Any]] = []
    try:
        from fractalpus.autopilot.multi_repo_hub import list_enrolled_repos

        raw_entries = list_enrolled_repos(hub_dir=hub_dir)
        if isinstance(raw_entries, list):
            entries = [e for e in raw_entries if isinstance(e, dict)]
    except Exception:  # noqa: BLE001
        entries = []

    out: list[Path] = []
    seen: set[str] = set()

    def _add(raw_path: Any) -> None:
        if raw_path is None:
            return
        text = str(raw_path).strip()
        if not text:
            return
        try:
            cand = Path(text).expanduser().resolve()
        except (OSError, ValueError):
            return
        if not cand.is_dir():
            return
        key = os.path.normcase(str(cand)) if os.name == "nt" else str(cand)
        if key not in seen:
            seen.add(key)
            out.append(cand)

    for entry in entries:
        _add(entry.get("repo_dir") or entry.get("repo_root") or entry.get("path"))
    if explicit_repo:
        _add(explicit_repo)
    for raw_t in target_repos or []:
        _add(raw_t)
    return out


def cmd_gear_apply_spec(args: argparse.Namespace) -> int:
    """Validate and dry-run or atomically apply a ``model-gearing`` execution spec."""
    from fractalpus.skill_prefs.emergent_interview import inspect_project_context
    from fractalpus.skill_prefs.model_gearing_interview import (
        MODEL_TIER_KEYS,
        _compute_diff_lines,
        build_model_gearing_execution_spec,
        detect_repo_override_notice,
        normalize_gearing_scope,
        render_model_gearing_diff,
        render_multi_repo_gearing_table,
    )

    cli = get_cli_module()
    gs = _import_gear_shifting()
    emit_json = bool(getattr(args, "json", False))
    repo_dir = Path(args.repo).expanduser().resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
    cfg_path = Path(args.config).expanduser().resolve() if getattr(args, "config", None) else None

    spec_inline = getattr(args, "spec", None)
    if spec_inline is None:
        spec_inline = getattr(args, "spec_json", None)
    spec_file = getattr(args, "spec_file", None)
    answers_inline = getattr(args, "answers", None)
    answers_file = getattr(args, "answers_file", None)

    try:
        if spec_inline is not None or spec_file is not None:
            spec = _load_json_payload(
                json_str=spec_inline,
                file_path=spec_file,
                label="spec",
            )
        elif answers_inline is not None or answers_file is not None:
            answers = _load_json_payload(
                json_str=answers_inline,
                file_path=answers_file,
                label="answers",
            )
            context = inspect_project_context(repo_dir)
            spec = build_model_gearing_execution_spec(
                context,
                answers,
                repo_root=repo_dir,
                config_path=cfg_path,
                hub_dir=getattr(args, "hub_dir", None),
            )
        else:
            spec = _load_json_payload(json_str=None, file_path=None, label="spec")
    except (ValueError, TypeError, json.JSONDecodeError, OSError) as exc:
        return _emit_gear_error(str(exc), emit_json=emit_json, code=2)

    raw_scope_input = str(getattr(args, "scope", None) or spec.get("scope") or "repo").strip().lower()
    if raw_scope_input not in ("repo", "global", "all_enrolled", "all-enrolled", "enrolled"):
        return _emit_gear_error(
            f"invalid scope {raw_scope_input!r}; expected 'repo', 'global', or 'all_enrolled'",
            emit_json=emit_json,
            code=2,
        )
    raw_scope = normalize_gearing_scope(raw_scope_input, default="repo")
    plugin_root = cli.find_plugin_root()
    dry_run = bool(getattr(args, "dry_run", False))
    refresh_flag = bool(getattr(args, "refresh_agents_md", False)) or bool(spec.get("refresh_agents_md", False))

    if raw_scope == "all_enrolled":
        target_repos = _resolve_enrolled_target_repos(
            hub_dir=getattr(args, "hub_dir", None),
            explicit_repo=getattr(args, "repo", None),
            target_repos=getattr(args, "target_repo", None),
        )
        if not target_repos:
            return _emit_gear_error(
                "no existing enrolled target repositories found for scope 'all_enrolled'",
                emit_json=emit_json,
                code=2,
                to_stderr=True,
            )

        # PHASE 1 — ALL-OR-NOTHING FAIL-CLOSED VALIDATION BEFORE WRITING ANY REPO
        prepared: list[dict[str, Any]] = []
        for t_repo in target_repos:
            t_path = _resolve_apply_spec_target(
                scope="repo",
                config_arg=None,
                repo_dir=t_repo,
                plugin_root=plugin_root,
                emit_json=False,
            )
            if t_path is None:
                return _emit_gear_error(
                    f"refusing to write config for target repo {t_repo}",
                    emit_json=emit_json,
                    code=2,
                    to_stderr=True,
                )
            plan_item, err = _prepare_target_gearing_update(
                cli=cli,
                gs=gs,
                plugin_root=plugin_root,
                repo_dir=t_repo,
                target=t_path,
                scope="all_enrolled",
                spec=spec,
                model_tier_keys=MODEL_TIER_KEYS,
                compute_diff_lines_fn=_compute_diff_lines,
                render_diff_fn=render_model_gearing_diff,
                dry_run=dry_run,
            )
            if err is not None or plan_item is None:
                code, msg = err if err is not None else (1, "validation failed")
                return _emit_gear_error(
                    f"[{t_repo.name}] {msg} (aborted all_enrolled; zero files written)",
                    emit_json=emit_json,
                    code=code,
                    to_stderr=True,
                )
            prepared.append(plan_item)

        # PHASE 2 — DRY-RUN OR ATOMIC APPLY
        target_results: list[dict[str, Any]] = []
        for plan_item in prepared:
            t_repo = plan_item["repo_dir"]
            t_path = plan_item["target"]
            diff_lines = plan_item["diff_lines"]
            has_changes = bool(
                diff_lines
                and not (len(diff_lines) == 1 and str(diff_lines[0]).lower().startswith("no changes"))
            )
            agents_updated = False
            if not dry_run:
                cli._atomic_write_json(t_path, plan_item["cfg"])
                if refresh_flag:
                    agents_updated = _refresh_agents_md_tiers(t_repo, plan_item["after_models"])
            status = (
                "unchanged"
                if not has_changes
                else ("dry-run" if dry_run else "applied")
            )
            target_results.append(
                {
                    "repo_dir": str(t_repo),
                    "repo_name": plan_item["repo_name"],
                    "target_path": str(t_path),
                    "applied": not dry_run,
                    "agents_md_updated": agents_updated,
                    "status": status,
                    "diff_lines": diff_lines,
                    "summary_text": plan_item["summary_text"],
                    "before": plan_item["before"],
                    "after": plan_item["after"],
                }
            )

        table_text = render_multi_repo_gearing_table(target_results, dry_run=dry_run)
        receipt = {
            "ok": True,
            "dry_run": dry_run,
            "applied": not dry_run,
            "scope": "all_enrolled",
            "targets": target_results,
            "table": table_text,
            "summary_text": table_text,
        }
        if emit_json:
            print(json.dumps(receipt, indent=2))
        else:
            print(table_text)
        return 0

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    target = _resolve_apply_spec_target(
        scope=raw_scope,
        config_arg=getattr(args, "config", None),
        repo_dir=repo_dir,
        plugin_root=plugin_root,
        emit_json=emit_json,
    )
    if target is None:
        return 2

    plan_item, err = _prepare_target_gearing_update(
        cli=cli,
        gs=gs,
        plugin_root=plugin_root,
        repo_dir=repo_dir,
        target=target,
        scope=raw_scope,
        spec=spec,
        model_tier_keys=MODEL_TIER_KEYS,
        compute_diff_lines_fn=_compute_diff_lines,
        render_diff_fn=render_model_gearing_diff,
        dry_run=dry_run,
    )
    if err is not None or plan_item is None:
        code, msg = err if err is not None else (1, "validation failed")
        return _emit_gear_error(msg, emit_json=emit_json, code=code)

    agents_md_updated = False
    if not dry_run:
        cli._atomic_write_json(target, plan_item["cfg"])
        if refresh_flag and raw_scope == "repo":
            agents_md_updated = _refresh_agents_md_tiers(repo_dir, plan_item["after_models"])

    repo_override_notice = detect_repo_override_notice(repo_dir, scope=raw_scope)
    receipt = {
        "ok": True,
        "dry_run": dry_run,
        "applied": not dry_run,
        "scope": raw_scope,
        "target_path": str(target),
        "agents_md_updated": agents_md_updated,
        "repo_override_notice": repo_override_notice,
        "diff_lines": plan_item["diff_lines"],
        "summary_text": plan_item["summary_text"],
        "before": plan_item["before"],
        "after": plan_item["after"],
    }
    if emit_json:
        print(json.dumps(receipt, indent=2))
    else:
        print(plan_item["summary_text"])
        if repo_override_notice:
            print(repo_override_notice)
        if not dry_run and agents_md_updated:
            print(f"Refreshed managed model-tier summary in {repo_dir / 'AGENTS.md'}")
    return 0


def register_models_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_models = subparsers.add_parser("models", help="Inspect or update model tiers in one command.")
    models_sub = p_models.add_subparsers(dest="models_command", required=True)

    p_m_show = models_sub.add_parser("show", help="Show effective model tiers and bans.")
    p_m_show.add_argument("--repo", help="Repository directory to read .ops/fractalpus.json from.")
    p_m_show.add_argument("--config", help="Explicit config JSON path.")
    p_m_show.add_argument("--json", action="store_true", help="Output JSON.")
    p_m_show.set_defaults(func=cmd_models_show)

    p_m_set = models_sub.add_parser("set", help="Atomically update model tiers and/or banned models.")
    p_m_set.add_argument("--l0", help="Model ID for L0.")
    p_m_set.add_argument("--l1", help="Model ID for L1.")
    p_m_set.add_argument("--l2", help="Model ID for L2.")
    p_m_set.add_argument("--l3", help="Model ID for L3.")
    p_m_set.add_argument("--l3-subagent", dest="l3_subagent", help="Model ID for L3 leaf subagents.")
    p_m_set.add_argument("--worker", help="Model ID for workers.")
    p_m_set.add_argument("--subagent", help="Model ID for subagents.")
    p_m_set.add_argument("--peer-sniper", dest="peer_sniper", help="Model ID for peer sniper / second-opinion reviewer.")
    p_m_set.add_argument("--ban", action="append", help="Banned model name/substring (repeatable or comma-separated).")
    p_m_set.add_argument("--ban-mode", dest="ban_mode", choices=("merge", "replace"), default=None, help="How --ban updates universal_substrings: merge or replace.")
    p_m_set.add_argument("--unban", action="append", help="Remove banned model name/substring (repeatable or comma-separated).")
    p_m_set.add_argument("--clear-bans", action="store_true", help="Clear banned_models list.")
    p_m_set.add_argument("--repo", help="Repository directory whose .ops/fractalpus.json should be updated.")
    p_m_set.add_argument("--config", help="Explicit config JSON path to update.")
    p_m_set.set_defaults(func=cmd_models_set)
    return p_models


def register_preset_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_preset = subparsers.add_parser("preset", help="List or apply a config preset from examples/.")
    p_preset.add_argument("name", nargs="?", help="Preset name (e.g. balanced, frontier-heavy, budget-fast).")
    p_preset.add_argument("--list", action="store_true", help="List available presets.")
    p_preset.add_argument("--repo", help="Target repository directory.")
    p_preset.add_argument("--config", help="Explicit target config JSON path.")
    p_preset.set_defaults(func=cmd_preset)
    return p_preset


def _add_gear_set_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--scope", default="org", help="Scope: org, epic:<N>, slot:<name>, or path:<glob>.")
    parser.add_argument("--min-gear", dest="min_gear", help="Minimum gear bound.")
    parser.add_argument("--max-gear", dest="max_gear", help="Maximum gear bound.")
    parser.add_argument("--override", action="store_true", help="Explicit human override (may expand envelope).")
    parser.add_argument("--repo", help="Repository directory whose .ops/fractalpus.json should be updated.")
    parser.add_argument("--config", help="Explicit target config JSON path.")
    parser.add_argument("--json", action="store_true", help="Output JSON.")


def register_gear_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_gear = subparsers.add_parser("gear", help="Inspect or set automatic transmission gears (eco/cruise/high/overdrive).")
    gear_sub = p_gear.add_subparsers(dest="gear_command", required=True)

    p_g_show = gear_sub.add_parser("show", help="Show effective gear, envelope, and safe model buckets.")
    p_g_show.add_argument("--scope", default="org", help="Scope: org, epic:<N>, slot:<name>, or path:<glob>.")
    p_g_show.add_argument("--repo", help="Repository directory to read .ops/fractalpus.json from.")
    p_g_show.add_argument("--config", help="Explicit config JSON path.")
    p_g_show.add_argument("--json", action="store_true", help="Output JSON.")
    p_g_show.set_defaults(func=cmd_gear_show)

    p_g_set = gear_sub.add_parser("set", help="Set transmission gear and/or [min_gear, max_gear] envelope.")
    p_g_set.add_argument("gear", help="Target gear.")
    _add_gear_set_options(p_g_set)
    p_g_set.set_defaults(func=cmd_gear_set)

    for shorthand_gear in ("eco", "cruise", "high", "overdrive"):
        p_g_short = gear_sub.add_parser(
            shorthand_gear,
            help=f"Shorthand for `gear set {shorthand_gear}`.",
        )
        _add_gear_set_options(p_g_short)
        p_g_short.set_defaults(func=cmd_gear_set, gear=shorthand_gear)

    p_g_interview = gear_sub.add_parser(
        "interview",
        help="Generate adaptive model-gearing interview rounds or a compiled execution spec.",
    )
    p_g_interview.add_argument("--repo", help="Repository directory to inspect.")
    p_g_interview.add_argument("--config", help="Explicit config JSON path.")
    p_g_interview.add_argument("--hub-dir", dest="hub_dir", help="Optional multi-repo autopilot hub directory for enrolled repo discovery.")
    p_g_interview.add_argument("--answers", dest="answers", help="Inline JSON object of prior/selected answers or @<path> (use @- for stdin).")
    p_g_interview.add_argument("--answers-json", dest="answers_json", help="Inline JSON object of prior/selected answers (or @<path>).")
    p_g_interview.add_argument("--answers-file", dest="answers_file", help="Path to JSON file of answers (or '-' for stdin).")
    p_g_interview.add_argument("--round", choices=("1", "2", "all"), default="all", help="Interview round to emit.")
    p_g_interview.add_argument(
        "--ask-question-payload",
        dest="ask_question_payload",
        action="store_true",
        help="Output Antigravity ask_question compatible payloads.",
    )
    p_g_interview.add_argument(
        "--build-spec",
        dest="build_spec",
        action="store_true",
        help="Compile answers into a deterministic apply-spec JSON object.",
    )
    p_g_interview.add_argument("--json", action="store_true", help="Output JSON.")
    p_g_interview.set_defaults(func=cmd_gear_interview)

    p_g_apply = gear_sub.add_parser(
        "apply-spec",
        help="Validate and dry-run or atomically apply a model-gearing execution spec.",
    )
    p_g_apply.add_argument("--spec", dest="spec", help="Inline spec JSON object or @<path> (use @- for stdin).")
    p_g_apply.add_argument("--spec-file", dest="spec_file", help="Path to spec JSON file (or '-' for stdin).")
    p_g_apply.add_argument("--spec-json", dest="spec_json", help="Inline spec JSON object (or @<path>).")
    p_g_apply.add_argument("--answers", dest="answers", help="Inline interview answers JSON object or @<path> (compiles spec automatically).")
    p_g_apply.add_argument("--answers-file", dest="answers_file", help="Path to interview answers JSON file (or '-' for stdin; compiles spec automatically).")
    p_g_apply.add_argument(
        "--scope",
        choices=("repo", "global", "all_enrolled"),
        default=None,
        help="Override config save scope (repo, global, or all_enrolled).",
    )
    p_g_apply.add_argument("--repo", help="Repository directory for repo-scoped config and AGENTS.md refresh.")
    p_g_apply.add_argument(
        "--hub-dir",
        dest="hub_dir",
        help="Optional multi-repo autopilot hub directory for all_enrolled discovery.",
    )
    p_g_apply.add_argument(
        "--target-repo",
        dest="target_repo",
        action="append",
        help="Explicit target repository directory for all_enrolled (repeatable).",
    )
    p_g_apply.add_argument("--config", help="Explicit target config JSON path.")
    p_g_apply.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview before/after diff without writing.")
    p_g_apply.add_argument(
        "--refresh-agents-md",
        dest="refresh_agents_md",
        action="store_true",
        help="Refresh managed model-tier summary inside repo AGENTS.md.",
    )
    p_g_apply.add_argument("--json", action="store_true", help="Output JSON.")
    p_g_apply.set_defaults(func=cmd_gear_apply_spec)
    return p_gear


register_command(
    CommandSpec(
        name="models",
        help="Inspect or update model tiers in one command.",
        register_parser=register_models_parser,
        handler=None,
        group="routing",
    )
)
register_command(
    CommandSpec(
        name="preset",
        help="List or apply a config preset from examples/.",
        register_parser=register_preset_parser,
        handler=cmd_preset,
        group="routing",
    )
)

COMMAND_SPEC = CommandSpec(
    name="gear",
    help="Inspect or set automatic transmission gears (eco/cruise/high/overdrive).",
    register_parser=register_gear_parser,
    handler=None,
    group="routing",
)
