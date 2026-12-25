"""Fractalpus CLI — zero-dependency setup, project adapter, and single-file model-tier editor.

Commands:
  fractalpus init <repo_dir>       Stamp .ops/fractalpus.json, MISSION.json, CURRENT.md, AGENTS.md, and optional .codex/ hooks.
  fractalpus install               Link (symlink/NTFS junction) or copy Fractalpus into the Antigravity plugins directory.
  fractalpus status                Report plugin version, install mode/target, repo schema version, and legacy plugin conflicts.
  fractalpus upgrade               Refresh plugin install, migrate .ops/ config & AGENTS.md managed block, and report legacy plugins.
  fractalpus models show           Display effective model tiers and banned models.
  fractalpus models set [flags]    Atomically update model tiers and/or banned models in ONE command.
  fractalpus preset <name|--list>  List or apply a preset config from examples/.
  fractalpus doctor                Validate config, git, gh CLI, hooks, and repo state.
  fractalpus metrics               Aggregate empirical cross-wave RSI telemetry or routing summary.
  fractalpus top                   Show human-first live ASCII tree of active agent conversations.
  fractalpus bus <args...>         Forward commands verbatim to org_bus.
  fractalpus board <args...>       Forward commands verbatim to gh_board.
  fractalpus train <args...>       Forward commands verbatim to merge_train.
  fractalpus watch <args...>       Forward commands verbatim to jev_watch.
  fractalpus crosscheck <args...>  Forward commands verbatim to behavioral_crosscheck.
  fractalpus vitals <args...>      Forward commands verbatim to org_vitals.
  fractalpus cul <subcmd>          Desktop/window CUL operator, capture, probe, topology, replay, auth, and kill-switch.
  fractalpus team <subcmd>         Multi-human co-swarm join, lease, renew, release, status, and branch.
  fractalpus contribute <subcmd>   Contributor economy: claim issues, check status, verify PRs, reputation, and gates.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import importlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path
from typing import Any

# Default fallback config used only if fractalpus.config.json is absent.
_FALLBACK_DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": "1.0",
    "org_name": "Fractalpus",
    "models": {
        "l0": "gemini-4-neon-high",
        "l1": "gemini-helium-high",
        "l2": "gemini-helium-medium",
        "l3": "gemini-helium-medium",
        "l3_subagent": "gemini-helium-low",
        "worker": "gemini-helium-low",
        "subagent": "gemini-helium-low",
        "peer_sniper": "gpt-6.3-astra",
        "peer_sniper_effort": "high",
        "allowed_l0_models": [
            "gemini-4-neon-xhigh",
            "gemini-4-neon-high",
            "gemini-helium-medium",
            "gemini-helium-low",
        ],
        "allowed_child_models": [
            "gemini-helium-high",
            "gemini-helium-medium",
            "gemini-helium-low",
        ],
        "allowed_peer_sniper_models": ["gpt-6.3-astra"],
        "aliases": {},
        "role_overrides": {},
    },
    "banned_models": {
        "universal_substrings": [
            "flash_lite",
            "flash-lite",
            "claude",
            "anthropic",
            "opus",
            "sonnet",
            "haiku",
            "hydrogen",
        ],
        "child_only_substrings": [],
    },
    "shift_budgets": {
        "yellow_steps": 75,
        "red_steps": 100,
        "yellow_turns": 15,
        "red_turns": 20,
        "yellow_context_pct": 0.25,
        "red_context_pct": 0.4,
        "context_window_tokens": 1_000_000,
        "yellow_age_hours": 1.0,
        "red_age_hours": 2.0,
        "yellow_transcript_mb": 1.0,
        "red_transcript_mb": 2.5,
        "pcp_rotation_compactions": 1,
        "red_compactions": 2,
        "max_pcp_chars": 8192,
        "max_single_pin_chars": 400,
        "max_pins_block_chars": 1600,
        "max_current_chars": 4096,
        "by_level": {
            "L0": {
                "yellow_turns": 50,
                "red_turns": 60,
            },
            "L1": {
                "yellow_turns": 15,
                "red_turns": 20,
            },
            "L2": {
                "yellow_turns": 15,
                "red_turns": 20,
            },
            "L3": {
                "yellow_turns": 15,
                "red_turns": 20,
            },
        },
    },
    "paths": {
        "worktree_root": "",
        "ops_runtime_dir": "",
        "current_state_path": ".ops/CURRENT.md",
        "shifts_dir": "",
    },
    "interactive_defaults": {
        "level": "l0",
        "role": "coordinator",
    },
    "github": {
        "repo": "",
        "enforce_issue_binding": True,
        "require_sub_issues_per_wave": True,
        "labels": {
            "status": ["status:ready", "status:in-progress", "status:in-review", "status:blocked"],
            "level": ["level:l0", "level:l1", "level:l2", "level:l3"],
            "priority": ["priority:p0", "priority:p1", "priority:p2"],
            "type": ["type:epic", "type:feature", "type:bug", "type:hygiene"],
        },
        "peer_swarms": [],
    },
    "safety_rails": {
        "forbidden_path_patterns": [],
        "max_staged_blob_mb": 50,
        "block_force_push": True,
        "block_no_verify": True,
        "block_direct_main_push": True,
        "block_rm_rf_worktree": True,
        "block_kill_by_name": True,
    },
    "topology": {
        "fanout_law": {
            "L0": "org_bus:L1",
            "L1": "org_bus:L2",
            "L2": "swarm:worker|org_bus:L3",
            "L3": "swarm:subagent",
        },
        "enforce_topology_hook": True,
        "forbid_direct_code_edits_at": ["L0", "L1"],
        "allowed_coordinator_edit_globs": [
            ".ops/**",
            "**/SHIFT_HANDOFF.*",
            "**/deliverable.md",
            "**/DONE.json",
            "**/*_brief.md",
        ],
        "max_parallel_l1": None,
        "max_parallel_l2_per_l1": None,
        "max_workers_per_l2": None,
        "max_parallel_l3_per_l2": None,
        "max_subagents_per_l3": None,
        "l2_direct_edit_soft_limit": 2,
        "l2_enforce_mode": "nudge",
    },
    "planning": {
        "enabled": True,
        "auto_research_before_plan": True,
        "require_issue_plan": False,
        "default_max_l2_per_l1": None,
    },
    "routing": {
        "mode": "balanced",
        "allow_fallback": True,
        "respect_role_overrides": True,
    },
    "chief_of_staff": {
        "enabled": True,
        "role": "chief_of_staff",
        "default_model_tier": "worker",
        "allow_at_levels": ["L0", "L1", "L2", "L3"],
    },
    "supervisor": {
        "enabled": True,
        "stall_seconds": 420,
        "loop_threshold": 3,
        "max_restarts": 1,
        "restart_policy": "one_for_one",
        "auto_escalate_model": True,
    },
    "graveyard": {
        "enabled": True,
        "path": ".ops/graveyard.jsonl",
        "inject_max_scars": 3,
        "inject_max_chars": 800,
        "require_receipt_verified": True,
    },
    "contract_lock": {
        "enabled": True,
        "lockfile": ".ops/contract.sha256",
    },
    "merge_train": {
        "enabled": True,
        "ast_interface_check": True,
        "default_test_cmd": "python -B -m pytest -q",
    },
    "adaptive_routing": {
        "mode": "shadow",
        "ledger_path": ".ops/routing_ledger.jsonl",
        "high_risk_threshold": 0.7,
        "min_samples_for_rec": 5,
    },
    "cul": {
        "enabled": False,
        "kill_switch_path": ".ops/cul_kill_switch",
        "max_lease_ttl_sec": 120,
        "allowed_tiers": ["L0", "L1", "L2", "L3"],
        "hwnd_allowlist": [],
        "process_allowlist": [],
        "outcomes_log_path": ".ops/cul_outcomes.jsonl",
    },
    "antigravity_project_id": "",
}

_MODEL_KEY_MAP = {
    "l0": "l0",
    "l1": "l1",
    "l2": "l2",
    "l3": "l3",
    "l3_subagent": "l3_subagent",
    "worker": "worker",
    "subagent": "subagent",
    "peer_sniper": "peer_sniper",
}

_VALID_L2_ENFORCE_MODES: tuple[str, ...] = ("off", "nudge", "strict")


def find_plugin_root() -> Path:
    """Locate the Fractalpus plugin/repo root directory."""
    for env_var in ("FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        env_root = os.environ.get(env_var, "").strip()
        if env_root:
            cand = Path(env_root).expanduser().resolve()
            if cand.is_dir():
                return cand
    # scripts/fractalpus_cli.py -> plugin root is parent of scripts/
    # Handles both repo checkouts and <site-packages>/fractalpus/_plugin_root/scripts/.
    source_root = Path(__file__).resolve().parent.parent
    if (source_root / "fractalpus.config.json").is_file():
        return source_root
    # Installed wheel package bundle: <site-packages>/fractalpus/_plugin_root
    try:
        spec = importlib.util.find_spec("fractalpus")
    except (ImportError, ValueError):
        spec = None
    if spec is not None and spec.origin:
        bundled = Path(spec.origin).resolve().parent / "_plugin_root"
        if (bundled / "fractalpus.config.json").is_file():
            return bundled
    wheel_share = Path(sys.prefix) / "share" / "fractalpus"
    if (wheel_share / "fractalpus.config.json").is_file():
        return wheel_share
    return source_root


def _read_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8-sig") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}, got {type(data).__name__}")
    return data


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _is_path_within(child: Path, parent: Path) -> bool:
    """Return True if *child* resolves inside *parent*."""
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _load_script_from_file(mod_key: str, script_path: Path) -> Any | None:
    """Load *script_path* via spec_from_file_location, reusing matching sys.modules entries."""
    resolved_target = script_path.resolve()
    base_name = script_path.stem
    for candidate_mod in (
        sys.modules.get(mod_key),
        sys.modules.get(f"scripts.{base_name}"),
        sys.modules.get(base_name),
    ):
        candidate_file = getattr(candidate_mod, "__file__", None) if candidate_mod is not None else None
        if candidate_file:
            try:
                if Path(candidate_file).resolve() == resolved_target:
                    return candidate_mod
            except OSError:
                pass
    spec = importlib.util.spec_from_file_location(mod_key, resolved_target)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_key] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_key, None)
        return None
    return mod


def _import_fractalpus_module(module_name: str, *, root: Path | None = None) -> Any:
    """Import ``fractalpus.<module_name>`` without mutating ``sys.path``."""
    full_name = f"fractalpus.{module_name}"
    try:
        return importlib.import_module(full_name)
    except ImportError:
        pass
    base_root = root if root is not None else Path(__file__).resolve().parent.parent
    parts = [p for p in module_name.split(".") if p]
    rel = Path(*parts)
    target = base_root / "fractalpus" / rel.with_suffix(".py")
    if not target.is_file():
        pkg_init = base_root / "fractalpus" / rel / "__init__.py"
        if pkg_init.is_file():
            target = pkg_init
    if not target.is_file():
        raise ImportError(f"Could not find {full_name} at {target}")
    mod = _load_script_from_file(full_name, target)
    if mod is None:
        raise ImportError(f"Could not load {full_name} from {target}")
    return mod


def _load_script_module(module_name: str, *, plugin_root: Path | None = None) -> Any | None:
    """Import a sibling runtime module safely in repo checkouts and installed wheels.

    Precedence:
    1. Explicit FRACTALPUS_ROOT / PLUGIN_ROOT scripts/<module_name>.py override.
    2. Package import (`importlib.import_module(f"scripts.{module_name}")`), ONLY when
       the imported module's `__file__` actually resides inside Fractalpus's own scripts
       directory (guards against unrelated downstream user `scripts` packages).
    3. Direct `spec_from_file_location` load from `resolved_root / "scripts"` or the
       CLI's sibling directory (without adding nonexistent directories to `sys.path`).
    """
    for env_var in ("FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        env_root = os.environ.get(env_var, "").strip()
        if not env_root:
            continue
        override_path = Path(env_root).expanduser().resolve() / "scripts" / f"{module_name}.py"
        if override_path.is_file():
            loaded = _load_script_from_file(f"_fractalpus_override_{module_name}", override_path)
            if loaded is not None:
                return loaded

    resolved_root = plugin_root if plugin_root is not None else find_plugin_root()
    root_scripts_dir = resolved_root / "scripts" if resolved_root is not None else None
    sibling_scripts_dir = Path(__file__).resolve().parent
    explicit_root_has_script = (
        plugin_root is not None
        and root_scripts_dir is not None
        and (root_scripts_dir / f"{module_name}.py").is_file()
    )

    try:
        pkg_mod = importlib.import_module(f"scripts.{module_name}")
    except ImportError:
        pkg_mod = None
    if pkg_mod is not None:
        pkg_file_raw = getattr(pkg_mod, "__file__", None)
        if pkg_file_raw:
            pkg_file = Path(pkg_file_raw)
            in_root_scripts = root_scripts_dir is not None and _is_path_within(pkg_file, root_scripts_dir)
            in_sibling_scripts = _is_path_within(pkg_file, sibling_scripts_dir)
            if in_root_scripts or (not explicit_root_has_script and in_sibling_scripts):
                return pkg_mod

    candidate_dirs: list[Path] = []
    if root_scripts_dir is not None:
        candidate_dirs.append(root_scripts_dir)
    candidate_dirs.append(sibling_scripts_dir)

    seen_dirs: set[Path] = set()
    for scripts_dir in candidate_dirs:
        if not scripts_dir.is_dir():
            continue
        try:
            resolved_dir = scripts_dir.resolve()
        except OSError:
            resolved_dir = scripts_dir
        if resolved_dir in seen_dirs:
            continue
        seen_dirs.add(resolved_dir)
        script_path = resolved_dir / f"{module_name}.py"
        if not script_path.is_file():
            continue
        loaded = _load_script_from_file(f"_fractalpus_script_{module_name}", script_path)
        if loaded is not None:
            return loaded
    return None


def _try_load_config_module(
    repo_dir: Path | None = None, config_path: Path | None = None
) -> dict[str, Any] | None:
    """Use scripts/config_loader.py when available so CLI stays 100% in sync with runtime."""
    plugin_root = find_plugin_root()
    config_loader = _load_script_module("config_loader", plugin_root=plugin_root)
    if config_loader is None:
        return None
    fn = getattr(config_loader, "load_config", None)
    if not callable(fn):
        return None
    try:
        return fn(
            cwd=repo_dir,
            plugin_root=plugin_root,
            explicit_config_path=config_path,
        )
    except Exception:
        return None


def _load_base_config(plugin_root: Path) -> dict[str, Any]:
    cfg_path = plugin_root / "fractalpus.config.json"
    if cfg_path.is_file():
        return _deep_merge(_FALLBACK_DEFAULT_CONFIG, _read_json(cfg_path))
    return dict(_FALLBACK_DEFAULT_CONFIG)


def _resolve_target_config_path(
    *, config_arg: str | None, repo_arg: str | None, create_if_missing: bool = False
) -> Path:
    if config_arg:
        return Path(config_arg).expanduser().resolve()
    repo_dir = Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd().resolve()
    for name in (".ops/fractalpus.json", ".ops/ORG_CONFIG.json"):
        cand = repo_dir / name
        if cand.is_file():
            return cand
    if repo_arg or create_if_missing:
        return repo_dir / ".ops" / "fractalpus.json"
    return find_plugin_root() / "fractalpus.config.json"


def _resolve_writable_target_config_path(
    *,
    config_arg: str | None,
    repo_arg: str | None,
    user_config: bool = False,
) -> Path:
    """Resolve a writable config target path via config_loader, failing closed on plugin/uninitialized targets."""
    plugin_root = find_plugin_root()
    config_loader_mod = _load_script_module("config_loader", plugin_root=plugin_root)
    resolve_fn = getattr(config_loader_mod, "resolve_writable_config_path", None) if config_loader_mod is not None else None
    if not callable(resolve_fn):
        if (
            config_loader_mod is not None
            and not isinstance(config_loader_mod, types.ModuleType)
            and config_arg
        ):
            target = Path(config_arg).expanduser().resolve()
            try:
                target.relative_to(plugin_root.resolve())
            except ValueError:
                return target
            raise RuntimeError(f"Refusing to write inside plugin root: {target}")
        raise RuntimeError("config_loader.resolve_writable_config_path is unavailable")
    return resolve_fn(
        config_path=config_arg,
        repo_root=repo_arg,
        user_config=user_config,
        cwd=Path.cwd().resolve(),
        plugin_root=plugin_root,
    )


def _resolve_writable_or_error(
    *,
    config_arg: str | None,
    repo_arg: str | None,
    emit_json: bool = False,
) -> Path | None:
    """Resolve a writable config target or emit ConfigError to stderr and return None."""
    plugin_root = find_plugin_root()
    config_loader_mod = _load_script_module("config_loader", plugin_root=plugin_root)
    config_error_cls = getattr(config_loader_mod, "ConfigError", None) if config_loader_mod is not None else None
    try:
        return _resolve_writable_target_config_path(config_arg=config_arg, repo_arg=repo_arg)
    except Exception as exc:
        if (isinstance(config_error_cls, type) and issubclass(config_error_cls, BaseException) and isinstance(exc, config_error_cls)) or type(exc).__name__ == "ConfigError":
            msg = json.dumps({"error": str(exc)}) if emit_json else f"error: {exc}"
            print(msg, file=sys.stderr)
            return None
        raise


def _try_load_migrations_module() -> Any | None:
    """Import scripts/migrations.py safely across repo checkouts and installed wheels."""
    return _load_script_module("migrations")


def _try_load_profiler_module() -> Any | None:
    """Import scripts/repo_profiler.py safely across repo checkouts and installed wheels."""
    return _load_script_module("repo_profiler")


def _try_load_rsi_metrics_module() -> Any | None:
    """Import scripts/rsi_metrics.py safely across repo checkouts and installed wheels."""
    return _load_script_module("rsi_metrics")


def _load_effective_config(repo_dir: Path | None = None, config_path: Path | None = None) -> dict[str, Any]:
    plugin_root = find_plugin_root()
    loaded = _try_load_config_module(repo_dir=repo_dir, config_path=config_path)
    if isinstance(loaded, dict):
        return loaded
    cfg = _load_base_config(plugin_root)
    user_cfg = Path.home() / ".config" / "fractalpus" / "config.json"
    if user_cfg.is_file():
        cfg = _deep_merge(cfg, _read_json(user_cfg))
    if repo_dir is not None:
        for name in (".ops/ORG_CONFIG.json", ".ops/fractalpus.json", ".ops/fractalpus.local.json"):
            p = repo_dir / name
            if p.is_file():
                cfg = _deep_merge(cfg, _read_json(p))
    if config_path is not None and config_path.is_file():
        cfg = _deep_merge(cfg, _read_json(config_path))
    return cfg


def _get_models_dict(cfg: dict[str, Any]) -> dict[str, str]:
    raw = cfg.get("models")
    if isinstance(raw, dict):
        return {k: str(v) for k, v in raw.items() if isinstance(v, str)}
    alt = cfg.get("model_tiers")
    if isinstance(alt, dict):
        return {k: str(v) for k, v in alt.items() if isinstance(v, str)}
    return {k: str(v) for k, v in _FALLBACK_DEFAULT_CONFIG["models"].items() if isinstance(v, str)}


def _get_banned_list(cfg: dict[str, Any]) -> list[str]:
    bm = cfg.get("banned_models")
    if isinstance(bm, dict):
        return [str(s) for s in (bm.get("universal_substrings") or []) if str(s).strip()]
    if isinstance(bm, list):
        return [str(s) for s in bm if str(s).strip()]
    return []


def _get_env_banned_substrings() -> list[str]:
    raw = os.environ.get("FRACTALPUS_BANNED_MODELS", "").strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _merge_banned_models(*sources: Any) -> dict[str, list[str]]:
    """Union universal and child-only banned-model substrings across config layers."""
    univ: list[str] = []
    child_only: list[str] = []
    seen_univ: set[str] = set()
    seen_child: set[str] = set()

    def _add(target: list[str], seen: set[str], value: Any) -> None:
        cleaned = str(value).strip()
        if not cleaned:
            return
        low = cleaned.lower()
        if low not in seen:
            seen.add(low)
            target.append(cleaned)

    for bm in sources:
        if isinstance(bm, dict):
            raw_u = bm.get("universal_substrings")
            if isinstance(raw_u, list):
                for item in raw_u:
                    _add(univ, seen_univ, item)
            raw_c = bm.get("child_only_substrings")
            if isinstance(raw_c, list):
                for item in raw_c:
                    _add(child_only, seen_child, item)
        elif isinstance(bm, list):
            for item in bm:
                _add(univ, seen_univ, item)
    return {
        "universal_substrings": univ,
        "child_only_substrings": child_only,
    }


def _find_banned_substring(
    model: str,
    cfg: dict[str, Any],
    *,
    allow_l0: bool = False,
) -> str | None:
    """Return the first matching banned substring (case-insensitive) for *model*, or None."""
    low = str(model or "").strip().lower()
    if not low:
        return None
    bm = cfg.get("banned_models")
    univ: list[str] = []
    child_only: list[str] = []
    if isinstance(bm, dict):
        univ = [str(s).strip().lower() for s in (bm.get("universal_substrings") or []) if str(s).strip()]
        if not allow_l0:
            child_only = [str(s).strip().lower() for s in (bm.get("child_only_substrings") or []) if str(s).strip()]
    elif isinstance(bm, list):
        univ = [str(s).strip().lower() for s in bm if str(s).strip()]
    for sub in (*univ, *child_only):
        if sub in low:
            return sub
    return None


def _with_l3_model_defaults(models: dict[str, str]) -> dict[str, str]:
    """Ensure L3 model tiers resolve safely via fallback on pre-6A configs."""
    out = dict(models)
    if not out.get("l3", "").strip():
        fallback_l3 = (out.get("worker") or out.get("l2") or "").strip()
        if fallback_l3:
            out["l3"] = fallback_l3
    if not out.get("l3_subagent", "").strip():
        fallback_l3_sub = (out.get("subagent") or out.get("worker") or out.get("l3") or "").strip()
        if fallback_l3_sub:
            out["l3_subagent"] = fallback_l3_sub
    return out


def _get_resolved_role_overrides(cfg: dict[str, Any]) -> dict[str, str]:
    """Resolve `models.role_overrides` against effective model tiers and aliases."""
    raw_models = cfg.get("models")
    if not isinstance(raw_models, dict):
        return {}
    raw_overrides = raw_models.get("role_overrides")
    if not isinstance(raw_overrides, dict):
        return {}
    aliases = raw_models.get("aliases") if isinstance(raw_models.get("aliases"), dict) else {}
    effective_models = _with_l3_model_defaults(_get_models_dict(cfg))

    def _apply_alias(model_id: str) -> str:
        val = aliases.get(model_id)
        if isinstance(val, str) and val.strip():
            return val.strip()
        return model_id

    tier_keys = ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper")
    resolved: dict[str, str] = {}
    for role, target in raw_overrides.items():
        if not isinstance(role, str) or not isinstance(target, str):
            continue
        role_clean = role.strip()
        target_clean = target.strip()
        if not role_clean or not target_clean:
            continue
        target_lower = target_clean.lower()
        if target_lower in tier_keys:
            tier_val = effective_models.get(target_lower, "").strip()
            resolved[role_clean] = _apply_alias(tier_val) if tier_val else target_clean
        else:
            resolved[role_clean] = _apply_alias(target_clean)
    return resolved


def _render_template(template_text: str, values: dict[str, str]) -> str:
    out = template_text
    for key, val in values.items():
        out = out.replace(f"{{{{{key}}}}}", val)
    return out


def _detect_github_repo(repo_dir: Path) -> str:
    """Return `owner/repo` strictly if `origin` points at GitHub, else empty string."""
    profiler_mod = _try_load_profiler_module()
    detector = getattr(profiler_mod, "detect_github_repo", None) if profiler_mod is not None else None
    if callable(detector):
        detected = detector(repo_dir)
        return str(detected) if detected else ""

    # Standalone fallback matching scripts/repo_profiler.py strict parsing rules.
    from urllib.parse import urlsplit

    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    raw = proc.stdout.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return ""
    scp_match = re.match(r"^[^/@\s:]+@(?P<host>github\.com):(?P<path>[^?\s#]+)$", raw, re.IGNORECASE)
    if scp_match:
        rel_path = scp_match.group("path")
    else:
        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in {"https", "http", "ssh", "git"}:
            return ""
        try:
            _ = parsed.port
        except ValueError:
            return ""
        if (parsed.hostname or "").lower() != "github.com":
            return ""
        rel_path = parsed.path
    cleaned = rel_path.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) < 2:
        return ""
    owner, repo = parts[0], parts[1]
    if owner in {".", ".."} or repo in {".", ".."} or ":" in owner or ":" in repo:
        return ""
    return f"{owner}/{repo}"


def _detect_repo_slug(repo_dir: Path) -> str:
    detected = _detect_github_repo(repo_dir)
    if detected:
        return detected
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        url = proc.stdout.strip()
        if url:
            if url.endswith(".git"):
                url = url[:-4]
            if ":" in url and not url.startswith(("http://", "https://")):
                return url.split(":", 1)[1].strip("/")
            parts = url.rstrip("/").split("/")
            if len(parts) >= 2:
                return f"{parts[-2]}/{parts[-1]}"
    except Exception:
        pass
    return ""


def _list_presets(plugin_root: Path) -> list[Path]:
    examples_dir = plugin_root / "examples"
    if not examples_dir.is_dir():
        return []
    return sorted(p for p in examples_dir.glob("*.json") if p.is_file())


def _resolve_preset_path(plugin_root: Path, name: str) -> Path:
    examples_dir = plugin_root / "examples"
    direct = Path(name).expanduser()
    if direct.is_file():
        return direct.resolve()
    candidates = [
        examples_dir / name,
        examples_dir / f"{name}.json",
        examples_dir / f"preset-{name}.json",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    available = [p.stem for p in _list_presets(plugin_root)]
    raise FileNotFoundError(
        f"Preset {name!r} not found in {examples_dir}. Available: {', '.join(available) or '(none)'}"
    )


def _apply_preset_to_path(preset_path: Path, target_path: Path) -> dict[str, Any]:
    plugin_root = find_plugin_root()
    preset_data = _read_json(preset_path)
    base = _read_json(target_path) if target_path.is_file() else _load_base_config(plugin_root)
    merged = _deep_merge(base, preset_data)
    _atomic_write_json(target_path, merged)
    return merged


def _read_plugin_meta(path: Path) -> dict[str, Any] | None:
    meta_path = path / "plugin.json"
    if not meta_path.is_file():
        return None
    try:
        return _read_json(meta_path)
    except Exception:
        return None


def _read_version_from_plugin_json(plugin_root: Path) -> str | None:
    meta = _read_plugin_meta(plugin_root)
    if not meta:
        return None
    ver = meta.get("version")
    if isinstance(ver, str) and ver.strip():
        return ver.strip()
    return None


def _read_version_from_pyproject(plugin_root: Path) -> str | None:
    pyproject = plugin_root / "pyproject.toml"
    if not pyproject.is_file():
        return None
    try:
        raw = pyproject.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        import tomllib  # type: ignore[import-not-found]

        data = tomllib.loads(raw)
        project = data.get("project")
        if isinstance(project, dict):
            ver = project.get("version")
            if isinstance(ver, str) and ver.strip():
                return ver.strip()
    except Exception:
        pass
    in_project = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_project = stripped == "[project]"
            continue
        if in_project:
            m = re.match(r'^version\s*=\s*["\']([^"\']+)["\']\s*$', stripped)
            if m:
                return m.group(1).strip()
    return None


def get_plugin_version(plugin_root: Path | None = None) -> str:
    """Return the canonical plugin SemVer from plugin.json (with pyproject.toml fallback)."""
    root = plugin_root.resolve() if plugin_root is not None else find_plugin_root()
    ver = _read_version_from_plugin_json(root)
    if ver:
        return ver
    ver = _read_version_from_pyproject(root)
    if ver:
        return ver
    return "0.0.0"


def _default_plugins_parent_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "plugins"


def _default_plugins_dir() -> Path:
    return _default_plugins_parent_dir() / "fractalpus"


def _absolute_no_follow(raw: Path) -> Path:
    """Return an absolute path without resolving a final symlink/junction component."""
    expanded = raw.expanduser()
    if expanded.name:
        return expanded.parent.resolve() / expanded.name
    return expanded.resolve()


def _is_junction(path: Path) -> bool:
    """Return True if *path* is a Windows NTFS directory junction."""
    if hasattr(os.path, "isjunction"):
        try:
            if os.path.isjunction(path):
                return True
        except OSError:
            pass
    if os.name != "nt":
        return False
    # Python 3.10-3.11 fallback: inspect reparse point attribute without following links.
    try:
        st = os.lstat(path)
    except OSError:
        return False
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if not (file_attrs & reparse_flag):
        return False
    reparse_tag = getattr(st, "st_reparse_tag", None)
    mount_point_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    if reparse_tag is not None:
        return reparse_tag == mount_point_tag
    if stat.S_ISLNK(st.st_mode):
        return False
    try:
        os.readlink(path)
        return True
    except OSError:
        return False


def _strip_win_extended_prefix(raw: str) -> str:
    if os.name == "nt":
        if raw.startswith("\\\\?\\UNC\\"):
            return "\\\\" + raw[len("\\\\?\\UNC\\") :]
        if raw.startswith("\\\\?\\"):
            return raw[len("\\\\?\\") :]
    return raw


def _read_link_target(path: Path) -> str | None:
    try:
        target = os.readlink(path)
    except OSError:
        return None
    return _strip_win_extended_prefix(target)


def _detect_install_mode(path: Path) -> str:
    if _is_junction(path):
        return "junction"
    if path.is_symlink():
        return "symlink"
    if path.exists():
        return "copy"
    return "not_installed"


def _same_path(a: Path, b: Path) -> bool:
    try:
        ra = os.path.normcase(os.path.normpath(str(a.resolve())))
        rb = os.path.normcase(os.path.normpath(str(b.resolve())))
        return ra == rb
    except OSError:
        return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))


_INSTALL_MARKER_FILE = ".fractalpus-managed"

_COPY_EXCLUDED_DIR_NAMES: tuple[str, ...] = (
    ".git",
    ".ops",
    "dist",
    "build",
    "node_modules",
    ".tmp",
    "__pycache__",
    ".pytest_cache",
    "venv",
    ".venv",
)
_COPY_IGNORE_PATTERNS: tuple[str, ...] = (
    *_COPY_EXCLUDED_DIR_NAMES,
    "*.pyc",
    "*.pyo",
    "*.pyd",
    "*.tmp",
    "*.egg-info",
)


def _norm_abs_path(path: Path) -> str:
    """Return a normalized, case-folded absolute real path string."""
    return os.path.normcase(os.path.normpath(os.path.realpath(str(path))))


def _norm_no_follow(path: Path) -> str:
    """Return a normalized, case-folded path string without following the final component."""
    return os.path.normcase(os.path.normpath(str(_absolute_no_follow(path))))


def _is_same_or_within_norm(child_norm: str, parent_norm: str) -> bool:
    """Return True if *child_norm* equals or is nested inside *parent_norm*."""
    if child_norm == parent_norm:
        return True
    try:
        return os.path.commonpath([child_norm, parent_norm]) == parent_norm
    except ValueError:
        return False


def _is_managed_install_target(path: Path) -> bool:
    """Return True if *path* is a symlink/junction or a Fractalpus-managed plugin directory."""
    if _is_junction(path) or path.is_symlink():
        return True
    if not path.is_dir():
        return False
    if (path / _INSTALL_MARKER_FILE).is_file():
        return True
    meta = _read_plugin_meta(path)
    if isinstance(meta, dict):
        name = meta.get("name")
        if isinstance(name, str) and name.strip().lower() == "fractalpus":
            return True
    return False


def _is_win_sharing_error(exc: BaseException) -> bool:
    """Return True if *exc* represents a Windows file-lock/sharing/permission error."""
    if getattr(exc, "winerror", None) in (5, 32, 33):
        return True
    return isinstance(exc, PermissionError)


def _clear_readonly_and_retry(func: Any, path: str, exc: BaseException) -> None:
    """shutil.rmtree error handler that clears read-only attributes and retries."""
    if not isinstance(exc, PermissionError):
        raise exc
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    except OSError:
        raise exc
    func(path)


def _rmtree_safe(path: Path) -> None:
    """Remove a directory tree, handling read-only files on Windows (Python 3.10+)."""
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_readonly_and_retry)
    else:
        def _onerror(func: Any, target: str, exc_info: tuple[Any, BaseException, Any]) -> None:
            _clear_readonly_and_retry(func, target, exc_info[1])

        shutil.rmtree(path, onerror=_onerror)


def _remove_install_target(dst: Path) -> None:
    """Safely remove an existing Fractalpus-managed install target without traversing links."""
    if not _is_managed_install_target(dst):
        raise PermissionError(
            f"Refusing to remove unmanaged target (not a symlink/junction, missing valid "
            f"plugin.json with name='fractalpus', and missing {_INSTALL_MARKER_FILE}): {dst}"
        )
    if _is_junction(dst):
        os.rmdir(dst)
    elif dst.is_symlink() or dst.is_file():
        dst.unlink()
    else:
        _win_retry_os_op(_rmtree_safe, dst)


def _create_junction(src: Path, dst: Path) -> None:
    """Create a native Windows NTFS directory junction pointing dst -> src."""
    if os.name != "nt":
        raise OSError("NTFS directory junctions are only supported on Windows")
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(dst), str(src)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not _is_junction(dst):
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        raise OSError(f"mklink /J failed: {detail}")


def _prompt_with_default(label: str, default: str = "") -> str:
    """Prompt interactively via input(), falling back cleanly on blank input or EOF."""
    prompt = f"{label} [{default}]: " if default else f"{label}: "
    try:
        answer = input(prompt)
    except (EOFError, KeyboardInterrupt):
        return default
    cleaned = answer.strip()
    return cleaned if cleaned else default


def _install_plugin_target(
    src: Path,
    dst: Path,
    mode: str,
    *,
    force: bool = False,
) -> tuple[bool, str, str]:
    """Install *src* into *dst* using *mode*. Returns `(ok, actual_mode, message)`."""
    src_resolved = src.resolve()
    dst_abs = _absolute_no_follow(dst)
    dst_is_link = _is_junction(dst_abs) or dst_abs.is_symlink()
    dst_exists = dst_abs.exists() or dst_is_link

    # P0-2: Reject equal or overlapping source/destination in BOTH directions before any mutation.
    # For a symlink/junction dst, compare its unfollowed location so replacing a live link
    # pointing at src with --mode copy remains allowed (P1-A2).
    src_norm = _norm_abs_path(src_resolved)
    dst_cmp_norm = _norm_no_follow(dst_abs) if dst_is_link else _norm_abs_path(dst_abs)
    if dst_cmp_norm == src_norm:
        return False, "error", f"target path cannot be the plugin source root itself: {dst_abs}"
    if _is_same_or_within_norm(dst_cmp_norm, src_norm):
        return False, "error", f"target path cannot be inside plugin source root ({src_resolved}): {dst_abs}"
    if _is_same_or_within_norm(src_norm, dst_cmp_norm):
        return False, "error", f"plugin source root ({src_resolved}) cannot be inside target path: {dst_abs}"

    # P0-1: Guard against overwriting/deleting unmanaged directories before touching anything.
    if dst_exists:
        if not force:
            return False, "error", f"target already exists: {dst_abs} (use --force to replace)"
        if not _is_managed_install_target(dst_abs):
            return (
                False,
                "error",
                f"refusing to remove unmanaged target (not a symlink/junction, missing valid "
                f"plugin.json with name='fractalpus', and missing {_INSTALL_MARKER_FILE}): {dst_abs}",
            )

    dst_abs.parent.mkdir(parents=True, exist_ok=True)

    chosen = mode
    if chosen in ("link", "symlink"):
        if dst_exists:
            _remove_install_target(dst_abs)
            dst_exists = False
            dst_is_link = False
        try:
            os.symlink(str(src_resolved), str(dst_abs), target_is_directory=True)
            return True, "symlink", f"symlinked {dst_abs} -> {src_resolved}"
        except OSError as exc:
            if os.name == "nt":
                try:
                    _create_junction(src_resolved, dst_abs)
                    return True, "junction", f"junctioned {dst_abs} -> {src_resolved}"
                except OSError as j_exc:
                    print(
                        f"warn: symlink failed ({exc}) and junction failed ({j_exc}); falling back to copy",
                        file=sys.stderr,
                    )
            else:
                print(f"warn: symlink failed ({exc}); falling back to copy", file=sys.stderr)
            chosen = "copy"
    elif chosen == "junction":
        if dst_exists:
            _remove_install_target(dst_abs)
            dst_exists = False
            dst_is_link = False
        if os.name == "nt":
            try:
                _create_junction(src_resolved, dst_abs)
                return True, "junction", f"junctioned {dst_abs} -> {src_resolved}"
            except OSError as exc:
                return False, "error", f"failed to create NTFS junction ({exc})"
        try:
            os.symlink(str(src_resolved), str(dst_abs), target_is_directory=True)
            return True, "symlink", f"symlinked {dst_abs} -> {src_resolved} (POSIX fallback for --mode junction)"
        except OSError as exc:
            return False, "error", f"failed to create symlink fallback for junction ({exc})"

    # P1-A1: Atomic sibling staging & swap for copy mode (with Windows sharing-error fallback).
    ignore = shutil.ignore_patterns(*_COPY_IGNORE_PATTERNS)
    staged_dir = Path(
        tempfile.mkdtemp(prefix=f".{dst_abs.name}.staging-", dir=str(dst_abs.parent))
    )
    backup_dir: Path | None = None
    try:
        shutil.copytree(src_resolved, staged_dir, ignore=ignore, dirs_exist_ok=True)
        if not (staged_dir / "plugin.json").is_file():
            return False, "error", f"staged copy missing plugin.json: {src_resolved}"

        if not dst_exists:
            try:
                os.replace(staged_dir, dst_abs)
            except OSError as exc:
                if _is_win_sharing_error(exc):
                    shutil.copytree(staged_dir, dst_abs, dirs_exist_ok=True)
                    return (
                        True,
                        "copy",
                        f"copied {src_resolved} -> {dst_abs} (in-place fallback after lock: {exc})",
                    )
                raise
            return True, "copy", f"copied {src_resolved} -> {dst_abs}"

        if dst_is_link:
            _remove_install_target(dst_abs)
            os.replace(staged_dir, dst_abs)
            return True, "copy", f"copied {src_resolved} -> {dst_abs}"

        backup_dir = dst_abs.parent / f".{dst_abs.name}.backup-{os.getpid()}-{os.urandom(4).hex()}"
        try:
            os.rename(dst_abs, backup_dir)
        except OSError as exc:
            if _is_win_sharing_error(exc):
                shutil.copytree(staged_dir, dst_abs, dirs_exist_ok=True)
                return (
                    True,
                    "copy",
                    f"copied {src_resolved} -> {dst_abs} (in-place fallback after lock: {exc})",
                )
            backup_dir = None
            raise

        try:
            os.rename(staged_dir, dst_abs)
        except OSError as swap_exc:
            # Roll back backup -> dst_abs if activating staged copy fails.
            rollback_err: OSError | None = None
            try:
                os.rename(backup_dir, dst_abs)
                backup_dir = None
            except OSError as rb_exc:
                rollback_err = rb_exc
            if _is_win_sharing_error(swap_exc) and rollback_err is None:
                shutil.copytree(staged_dir, dst_abs, dirs_exist_ok=True)
                return (
                    True,
                    "copy",
                    f"copied {src_resolved} -> {dst_abs} (in-place fallback after lock: {swap_exc})",
                )
            if rollback_err is not None:
                return (
                    False,
                    "error",
                    f"failed to activate staged copy at {dst_abs} ({swap_exc}) and rollback failed ({rollback_err})",
                )
            return False, "error", f"failed to activate staged copy at {dst_abs} (rolled back): {swap_exc}"

        # Swap succeeded; clean up backup directory (warn if Windows still holds a handle).
        try:
            _rmtree_safe(backup_dir)
        except OSError as rm_exc:
            if _is_win_sharing_error(rm_exc):
                print(
                    f"warn: replaced {dst_abs} but could not remove old backup {backup_dir} ({rm_exc})",
                    file=sys.stderr,
                )
            else:
                raise
        finally:
            backup_dir = None
        return True, "copy", f"copied {src_resolved} -> {dst_abs}"
    finally:
        if staged_dir.exists():
            try:
                _rmtree_safe(staged_dir)
            except OSError:
                pass


def cmd_init(args: argparse.Namespace) -> int:
    plugin_root = find_plugin_root()
    templates_dir = plugin_root / "templates"
    repo_dir = Path(args.repo_dir).expanduser().resolve()
    repo_dir.mkdir(parents=True, exist_ok=True)
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    is_unborn, _head_detail = _check_unborn_head(repo_dir)
    if is_unborn:
        if getattr(args, "bootstrap_main", False):
            boot_proc = subprocess.run(
                ["git", "-C", str(repo_dir), "commit", "--allow-empty", "-m", "chore: initial baseline"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if boot_proc.returncode == 0:
                print(f"[INIT] created initial baseline commit in {repo_dir}")
            else:
                print(
                    f"[WARN] --bootstrap-main failed in {repo_dir}: {(boot_proc.stderr or boot_proc.stdout).strip()}",
                    file=sys.stderr,
                )
        else:
            print(
                f"[WARN] unborn HEAD (0 commits) detected in {repo_dir}; "
                "run 'git commit --allow-empty -m \"chore: initial baseline\"' (or pass --bootstrap-main)",
                file=sys.stderr,
            )

    detected_gh = _detect_github_repo(repo_dir)
    project_name = args.project or repo_dir.name
    mission_text = args.mission or f"Ship reliable, tested progress in {project_name} with Fractalpus."
    preset_name = args.preset or ""
    explicit_gh_repo = (args.github_repo or "").strip()
    worktree_root = (args.worktree_root or "").strip()
    ops_runtime_dir = (args.ops_runtime_dir or "").strip()

    if args.interactive:
        print(f"Fractalpus interactive setup for {repo_dir}")
        project_name = _prompt_with_default("Project name", project_name)
        mission_default = args.mission or f"Ship reliable, tested progress in {project_name} with Fractalpus."
        mission_text = _prompt_with_default("Mission summary", mission_default)
        gh_default = explicit_gh_repo or detected_gh
        gh_answer = _prompt_with_default("GitHub repo (owner/repo, optional)", gh_default)
        if gh_answer:
            explicit_gh_repo = gh_answer
        worktree_root = _prompt_with_default("Machine-local worktree_root (optional, stored in .ops/fractalpus.local.json)", worktree_root)
        ops_runtime_dir = _prompt_with_default("Machine-local ops_runtime_dir (optional, stored in .ops/fractalpus.local.json)", ops_runtime_dir)
        available_presets = [
            p.stem[len("preset-") :] if p.stem.startswith("preset-") else p.stem
            for p in _list_presets(plugin_root)
        ]
        preset_label = (
            f"Preset ({', '.join(available_presets)}, optional)"
            if available_presets
            else "Preset (optional)"
        )
        preset_answer = _prompt_with_default(preset_label, preset_name)
        preset_name = preset_answer

    # 0. Optional repo auto-profiling (--auto)
    profiler_mod: Any | None = None
    auto_profile: dict[str, Any] | None = None
    auto_summary: dict[str, Any] | None = None
    if getattr(args, "auto", False):
        profiler_mod = _try_load_profiler_module()
        if profiler_mod is None or not callable(getattr(profiler_mod, "profile_repo", None)):
            print("error: repo profiler module (scripts/repo_profiler.py) is unavailable", file=sys.stderr)
            return 1
        auto_profile = profiler_mod.profile_repo(repo_dir)
        compact_fn = getattr(profiler_mod, "compact_profile_summary", None)
        if callable(compact_fn):
            auto_summary = compact_fn(auto_profile)
        else:
            mono = auto_profile.get("monorepo") if isinstance(auto_profile.get("monorepo"), dict) else {}
            cmds = auto_profile.get("commands") if isinstance(auto_profile.get("commands"), dict) else {}
            auto_summary = {
                "primary_stack": str(auto_profile.get("primary_stack") or "Generic"),
                "languages": list(auto_profile.get("languages") or []),
                "frameworks": list(auto_profile.get("frameworks") or []),
                "package_managers": list(auto_profile.get("package_managers") or []),
                "commands": {
                    "build": list(cmds.get("build") or []),
                    "test": list(cmds.get("test") or []),
                    "lint": list(cmds.get("lint") or []),
                    "typecheck": list(cmds.get("typecheck") or []),
                },
                "monorepo": {
                    "is_monorepo": bool(mono.get("is_monorepo", False)),
                    "tool": str(mono.get("tool") or ""),
                    "workspaces": list(mono.get("workspaces") or []),
                },
                "packages": list(auto_profile.get("packages") or []),
                "risk_globs": list(auto_profile.get("risk_globs") or []),
            }

    # 1. .ops/fractalpus.json (kept portable — never receives machine-local path overrides)
    cfg_target = ops_dir / "fractalpus.json"
    if preset_name:
        preset_path = _resolve_preset_path(plugin_root, preset_name)
        preset_data = _read_json(preset_path)
        cfg = _deep_merge(_load_base_config(plugin_root), preset_data)
    else:
        preset_data = {}
        cfg = _load_base_config(plugin_root)

    existing_cfg: dict[str, Any] | None = None
    existing_gh: dict[str, Any] = {}
    existing_mt: dict[str, Any] = {}
    auto_detected_applied = False

    if args.force or not cfg_target.is_file():
        if auto_summary is not None:
            if args.force and cfg_target.is_file() and not preset_name:
                try:
                    loaded_existing = _read_json(cfg_target)
                except Exception:
                    loaded_existing = None
                if isinstance(loaded_existing, dict):
                    existing_cfg = loaded_existing
                    if isinstance(existing_cfg.get("github"), dict):
                        existing_gh = existing_cfg["github"]
                    if isinstance(existing_cfg.get("merge_train"), dict):
                        existing_mt = existing_cfg["merge_train"]
                    cfg = _deep_merge(cfg, existing_cfg)
            cfg["repo_profile"] = auto_summary

            # Wire merge_train.default_test_cmd and merge_train.high_risk_globs from auto_profile
            mt_section = cfg.get("merge_train")
            if not isinstance(mt_section, dict):
                mt_section = dict(_FALLBACK_DEFAULT_CONFIG.get("merge_train", {}))
            else:
                mt_section = dict(mt_section)
            prof_cmds = auto_profile.get("commands") if isinstance(auto_profile, dict) and isinstance(auto_profile.get("commands"), dict) else {}
            test_cmds = [str(c).strip() for c in (prof_cmds.get("test") or []) if str(c).strip()]
            langs = set((auto_profile.get("languages") or []) if isinstance(auto_profile, dict) else [])
            existing_test_cmd = existing_mt.get("default_test_cmd")
            has_custom_test_cmd = (
                existing_test_cmd is not None
                and str(existing_test_cmd).strip() not in ("", "python -B -m pytest -q")
            )
            if not has_custom_test_cmd:
                if test_cmds:
                    config_loader_mod = _load_script_module("config_loader", plugin_root=plugin_root)
                    chain_fn = (
                        getattr(config_loader_mod, "chain_shell_commands", None)
                        if config_loader_mod is not None
                        else None
                    )
                    if callable(chain_fn):
                        mt_section["default_test_cmd"] = chain_fn(test_cmds, shell="auto")
                    else:
                        cleaned_cmds = [str(c).strip() for c in test_cmds if str(c).strip()]
                        mt_section["default_test_cmd"] = (
                            ""
                            if not cleaned_cmds
                            else (cleaned_cmds[0] if len(cleaned_cmds) == 1 else " && ".join(cleaned_cmds))
                        )
                elif "python" not in langs:
                    mt_section["default_test_cmd"] = ""
            prof_risk_globs = (auto_profile.get("risk_globs") or []) if isinstance(auto_profile, dict) else []
            existing_risk_globs = existing_mt.get("high_risk_globs")
            has_custom_risk_globs = (
                isinstance(existing_risk_globs, list)
                and len(existing_risk_globs) > 0
                and not preset_name
            )
            if prof_risk_globs and not has_custom_risk_globs:
                mt_section["high_risk_globs"] = list(prof_risk_globs)
            cfg["merge_train"] = mt_section

        gh_section = cfg.get("github")
        if not isinstance(gh_section, dict):
            gh_section = dict(_FALLBACK_DEFAULT_CONFIG["github"])
        if explicit_gh_repo:
            gh_section["repo"] = explicit_gh_repo
        elif not str(gh_section.get("repo") or "").strip() and detected_gh:
            gh_section["repo"] = detected_gh
            auto_detected_applied = True
        elif "repo" not in gh_section:
            gh_section["repo"] = ""
        if auto_detected_applied:
            for gh_flag in ("enforce_issue_binding", "require_sub_issues_per_wave"):
                if preset_name:
                    gh_section.setdefault(gh_flag, True)
                elif gh_flag not in existing_gh:
                    gh_section[gh_flag] = True
        elif not str(gh_section.get("repo") or "").strip():
            # Local-first repo (no GitHub repo configured)
            preset_gh = preset_data.get("github") if isinstance(preset_data.get("github"), dict) else {}
            if "enforce_issue_binding" not in preset_gh and "enforce_issue_binding" not in existing_gh:
                gh_section["enforce_issue_binding"] = False
            if "require_sub_issues_per_wave" not in preset_gh and "require_sub_issues_per_wave" not in existing_gh:
                gh_section["require_sub_issues_per_wave"] = False
        cfg["github"] = gh_section

        if getattr(args, "airgap", False):
            cfg["privacy"] = _deep_merge(
                cfg.get("privacy") if isinstance(cfg.get("privacy"), dict) else {},
                {"airgap_mode": True},
            )
            cfg["federated_tablets"] = _deep_merge(
                cfg.get("federated_tablets") if isinstance(cfg.get("federated_tablets"), dict) else {},
                {"export_enabled": False},
            )
            cfg["gear_state"] = _deep_merge(
                cfg.get("gear_state") if isinstance(cfg.get("gear_state"), dict) else {},
                {
                    "default": "eco",
                    "min_gear": "eco",
                    "max_gear": "cruise",
                    "scopes": {},
                },
            )
            cfg["models"] = _deep_merge(
                cfg.get("models") if isinstance(cfg.get("models"), dict) else {},
                {
                    "l0": "gemini-4-neon-xhigh",
                    "l1": "gemini-helium-medium",
                    "l2": "gemini-helium-medium",
                    "l3": "gemini-helium-low",
                    "l3_subagent": "gemini-helium-low",
                    "worker": "gemini-helium-low",
                    "subagent": "gemini-helium-low",
                    "chief_of_staff": "gemini-helium-low",
                },
            )
            cfg["paths"] = _deep_merge(
                cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {},
                {
                    "ops_runtime_dir": ".ops",
                    "shifts_dir": ".ops/shifts",
                },
            )
        bm_sec = cfg.get("banned_models")
        if not isinstance(bm_sec, dict):
            bm_sec = {}
        bm_sec.setdefault("mode", "merge")
        bm_sec.setdefault("universal_substrings", [])
        bm_sec.setdefault("child_only_substrings", [])
        bm_sec.setdefault("unban_substrings", [])
        bm_sec.setdefault("child_only_unban_substrings", [])
        bm_sec.setdefault("allow_overrides", [])
        cfg["banned_models"] = bm_sec
        schema_ref = cfg.get("$schema")
        if (
            isinstance(schema_ref, str)
            and schema_ref.strip()
            and not schema_ref.startswith(("http://", "https://"))
            and not (cfg_target.parent / schema_ref).is_file()
        ):
            cfg.pop("$schema", None)
        pr_sec = cfg.get("peer_reviewers")
        if isinstance(pr_sec, dict):
            for _pr_cfg in pr_sec.values():
                if isinstance(_pr_cfg, dict) and isinstance(_pr_cfg.get("default_model"), str):
                    _dm = _pr_cfg["default_model"]
                    if _dm and _find_banned_substring(_dm, cfg, allow_l0=False) is not None:
                        _pr_cfg["default_model"] = ""
        _atomic_write_json(cfg_target, cfg)
        print(f"wrote {cfg_target}")
    else:
        cfg = _deep_merge(cfg, _read_json(cfg_target))
        print(f"kept  {cfg_target} (use --force to overwrite)")

    # 1b. Machine-local .ops/fractalpus.local.json (gitignored via *.local.json)
    local_paths: dict[str, str] = {}
    if worktree_root:
        local_paths["worktree_root"] = worktree_root
    if ops_runtime_dir:
        local_paths["ops_runtime_dir"] = ops_runtime_dir
    if local_paths:
        local_target = ops_dir / "fractalpus.local.json"
        local_patch: dict[str, Any] = {"paths": local_paths}
        if args.force or not local_target.is_file():
            local_payload = local_patch
        else:
            try:
                existing_local = _read_json(local_target)
            except Exception as exc:
                print(
                    f"error: cannot merge into invalid JSON {local_target}: {exc} (fix file or pass --force)",
                    file=sys.stderr,
                )
                return 1
            local_payload = _deep_merge(existing_local, local_patch)
        _atomic_write_json(local_target, local_payload)
        print(f"wrote {local_target} (machine-local override; ensure *.local.json is gitignored)")

    # 1c. Always ensure .gitignore covers privacy patterns (.env, *.local.json)
    # and .ops/fractalpus.local.json when machine-local paths are configured.
    gitignore_path = repo_dir / ".gitignore"
    existing_gi = gitignore_path.read_text(encoding="utf-8") if gitignore_path.is_file() else ""
    gi_entries = {
        ln.strip()
        for ln in existing_gi.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    }
    gi_additions: list[str] = []
    for required_pat in (".env", "*.local.json", "*.cul-capture.png", "*.cul-capture.mp4"):
        if required_pat not in gi_entries and required_pat not in existing_gi:
            gi_additions.append(required_pat)
    if ".ops/" not in existing_gi and ".ops/captures/" not in existing_gi:
        gi_additions.append(".ops/captures/")
    if local_paths and not gi_entries.intersection(
        {".ops/fractalpus.local.json", "/.ops/fractalpus.local.json", ".ops/"}
    ):
        gi_additions.append(".ops/fractalpus.local.json")
    if gi_additions:
        prefix = "" if (not existing_gi or existing_gi.endswith("\n")) else "\n"
        _atomic_write_text(gitignore_path, existing_gi + prefix + "\n".join(gi_additions) + "\n")

    models = _get_models_dict(cfg)
    now_iso = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    repo_slug = explicit_gh_repo or _detect_repo_slug(repo_dir)
    if not repo_slug:
        print(
            "info: no git remote configured; leaving MISSION.json repo empty "
            "(pass --github-repo or set github.repo in .ops/fractalpus.json)"
        )

    tmpl_vars = {
        "PROJECT_NAME": project_name,
        "REPO_SLUG": repo_slug,
        "SCOPE_REPO": ".",
        "MISSION_TEXT": mission_text,
        "CREATED_AT": now_iso,
        "MODEL_L0": models.get("l0", _FALLBACK_DEFAULT_CONFIG["models"]["l0"]),
        "MODEL_L1": models.get("l1", _FALLBACK_DEFAULT_CONFIG["models"]["l1"]),
        "MODEL_L2": models.get("l2", _FALLBACK_DEFAULT_CONFIG["models"]["l2"]),
        "MODEL_WORKER": models.get("worker", _FALLBACK_DEFAULT_CONFIG["models"]["worker"]),
    }

    # 2. .ops/MISSION.json, .ops/CURRENT.md, AGENTS.md
    outputs = [
        (templates_dir / "MISSION.json.tmpl", ops_dir / "MISSION.json", args.force),
        (templates_dir / "CURRENT.md.tmpl", ops_dir / "CURRENT.md", args.force),
        (templates_dir / "AGENTS.project.md.tmpl", repo_dir / "AGENTS.md", args.force),
    ]
    missing_templates = [src for src, _dst, _overwrite in outputs if not src.is_file()]
    if missing_templates:
        missing_str = ", ".join(str(p) for p in missing_templates)
        print(f"error: missing required template(s): {missing_str}", file=sys.stderr)
        return 1
    for src, dst, overwrite in outputs:
        if overwrite or not dst.is_file():
            rendered = _render_template(src.read_text(encoding="utf-8"), tmpl_vars)
            if dst.name == "AGENTS.md":
                if auto_profile is not None and profiler_mod is not None:
                    head, sep, _tail = rendered.partition("## 3. Project-Specific Rules")
                    if sep:
                        rendered = head + profiler_mod.render_agents_project_rules(auto_profile)
                if "<!-- FRACTALPUS:MANAGED:START -->" not in rendered or "<!-- FRACTALPUS:MANAGED:END -->" not in rendered:
                    head, sep, tail = rendered.partition("## 3. Project-Specific Rules")
                    if sep:
                        rendered = (
                            "<!-- FRACTALPUS:MANAGED:START -->\n"
                            + head.rstrip()
                            + "\n<!-- FRACTALPUS:MANAGED:END -->\n\n"
                            + sep
                            + tail
                        )
                    else:
                        rendered = (
                            "<!-- FRACTALPUS:MANAGED:START -->\n"
                            + rendered.rstrip()
                            + "\n<!-- FRACTALPUS:MANAGED:END -->\n"
                        )
            _atomic_write_text(dst, rendered)
            print(f"wrote {dst}")
        else:
            print(f"kept  {dst} (use --force to overwrite)")

    # 2b. .ops/pcp/project.md overlay (Day-1 0-WARN SLO)
    pcp_project_path = ops_dir / "pcp" / "project.md"
    if args.force or not pcp_project_path.is_file():
        if auto_profile is not None and profiler_mod is not None:
            pcp_content = profiler_mod.render_project_pcp_md(auto_profile)
        else:
            pcp_content = (
                f"# Project PCP Overlay — {project_name}\n\n"
                "## Mission\n"
                f"{mission_text}\n\n"
                "## Project Context\n"
                "- Run `fractalpus init --auto` to populate stack detection and verification commands.\n"
            )
        _atomic_write_text(pcp_project_path, pcp_content)
        print(f"wrote {pcp_project_path}")
    else:
        print(f"kept  {pcp_project_path} (use --force to overwrite)")

    # 3. Optional .codex/ hooks
    if args.codex_hooks:
        codex_dir = repo_dir / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        hook_pairs = [
            (templates_dir / "codex_hooks.json", codex_dir / "hooks.json"),
            (templates_dir / "codex_run_hook.py", codex_dir / "run_hook.py"),
        ]
        for src, dst in hook_pairs:
            if not src.is_file():
                print(f"warn: missing codex template {src}", file=sys.stderr)
                continue
            if args.force or not dst.is_file():
                _atomic_write_text(dst, src.read_text(encoding="utf-8"))
                print(f"wrote {dst}")
            else:
                print(f"kept  {dst} (use --force to overwrite)")

    lock_path, lockfile_written = _sync_repo_lockfile(repo_dir, plugin_root)
    if lockfile_written:
        print(f"wrote {lock_path}")

    _mig = _try_load_migrations_module()
    if _mig is not None and callable(getattr(_mig, "register_fleet_repo", None)):
        try:
            _mig.register_fleet_repo(repo_dir, name=project_name, auto=True)
        except Exception:
            pass

    print(f"Fractalpus initialized in {repo_dir}")
    return 0


def _cleanup_stale_staging_dirs(
    parent_dir: Path,
    target_name: str = "fractalpus",
    stale_after_s: float = 300.0,
) -> None:
    """Best-effort removal of stale installer staging directories in *parent_dir*."""
    if not parent_dir.is_dir():
        return
    if not target_name.strip():
        return
    prefix = f".{target_name.lower()}.staging-"
    try:
        entries = list(parent_dir.iterdir())
    except OSError:
        return
    now = time.time()
    for entry in entries:
        if not entry.name.lower().startswith(prefix):
            continue
        if not entry.is_dir() or entry.is_symlink() or _is_junction(entry):
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        if stale_after_s > 0 and (now - st.st_mtime) < stale_after_s:
            continue
        try:
            shutil.rmtree(entry)
        except OSError:
            pass


def cmd_install(args: argparse.Namespace) -> int:
    src = find_plugin_root().resolve()
    dst = _absolute_no_follow(Path(args.target)) if args.target else _default_plugins_dir()
    _cleanup_stale_staging_dirs(dst.parent, dst.name)
    ok, _actual_mode, msg = _install_plugin_target(src, dst, args.mode, force=bool(args.force))
    if ok:
        print(msg)
        return 0
    print(f"error: {msg}", file=sys.stderr)
    return 1


_TEMP_PLUGIN_DIR_RE = re.compile(r"^\..*\.(?:staging|backup)-", re.IGNORECASE)


def _is_temp_plugin_dir(name: str) -> bool:
    """Return True if *name* is a dot-prefixed installer staging or backup directory."""
    if not name:
        return False
    lower = name.lower()
    return (
        lower.startswith(".fractalpus.staging-")
        or lower.startswith(".fractalpus.backup-")
        or bool(_TEMP_PLUGIN_DIR_RE.match(name))
    )


def _filter_legacy_plugins(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop dot-prefixed staging/backup temp dirs from legacy-plugin conflict reports."""
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name") or "").strip()
        if not raw_name:
            raw_path = str(item.get("path") or "").strip()
            raw_name = Path(raw_path).name if raw_path else ""
        if _is_temp_plugin_dir(raw_name):
            continue
        out.append(item)
    return out


_PLUGIN_MANIFEST_RELPATHS: tuple[tuple[str, ...], ...] = (
    ("plugin.json",),
    (".claude-plugin", "plugin.json"),
    (".codex-plugin", "plugin.json"),
)


def _detect_corrupt_plugins(plugins_dir: Path) -> list[dict[str, Any]]:
    """Detect sibling plugins with unreadable, malformed, or non-dict plugin.json manifests."""
    found: list[dict[str, Any]] = []
    if not plugins_dir.is_dir():
        return found
    for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.lower() == "fractalpus" or _is_temp_plugin_dir(entry.name):
            continue
        if not (entry.is_dir() or entry.is_symlink() or _is_junction(entry)):
            continue
        for rel_parts in _PLUGIN_MANIFEST_RELPATHS:
            manifest_path = entry.joinpath(*rel_parts)
            if not (manifest_path.is_file() or manifest_path.is_symlink()):
                continue
            try:
                raw = manifest_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                found.append({
                    "name": entry.name,
                    "path": str(entry),
                    "manifest_path": str(manifest_path),
                    "plugin_name": None,
                    "version": None,
                    "install_mode": _detect_install_mode(entry),
                    "reason": f"unreadable plugin.json ({manifest_path}): {exc}",
                    "corrupt": True,
                })
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                found.append({
                    "name": entry.name,
                    "path": str(entry),
                    "manifest_path": str(manifest_path),
                    "plugin_name": None,
                    "version": None,
                    "install_mode": _detect_install_mode(entry),
                    "reason": f"malformed JSON in {manifest_path}: {exc}",
                    "corrupt": True,
                })
                continue
            if not isinstance(data, dict):
                found.append({
                    "name": entry.name,
                    "path": str(entry),
                    "manifest_path": str(manifest_path),
                    "plugin_name": None,
                    "version": None,
                    "install_mode": _detect_install_mode(entry),
                    "reason": f"invalid plugin.json root (expected object, got {type(data).__name__}) in {manifest_path}",
                    "corrupt": True,
                })
    return found


def _detect_legacy_plugins(plugins_dir: Path) -> list[dict[str, Any]]:
    """Detect conflicting, legacy, or corrupt sibling plugins (e.g. megaultraswarm or duplicate fractalpus)."""
    found: list[dict[str, Any]] = []
    if not plugins_dir.is_dir():
        return found
    for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.lower() == "fractalpus" or _is_temp_plugin_dir(entry.name):
            continue
        if not (entry.is_dir() or entry.is_symlink() or _is_junction(entry)):
            continue
        meta = _read_plugin_meta(entry)
        plugin_name = str(meta.get("name") or "").strip() if meta else ""
        display_name = str(meta.get("displayName") or "").strip() if meta else ""
        plugin_version = str(meta.get("version") or "").strip() if meta and meta.get("version") is not None else None
        reasons: list[str] = []
        if "megaultraswarm" in entry.name.lower():
            reasons.append("legacy directory name matches 'megaultraswarm'")
        if "megaultraswarm" in plugin_name.lower():
            reasons.append("plugin.json name mentions 'megaultraswarm'")
        if "megaultraswarm" in display_name.lower():
            reasons.append("plugin.json displayName mentions 'megaultraswarm'")
        if plugin_name.lower() == "fractalpus":
            reasons.append("duplicates plugin.json name 'fractalpus'")
        if reasons:
            found.append({
                "name": entry.name,
                "path": str(entry),
                "plugin_name": plugin_name or None,
                "version": plugin_version,
                "install_mode": _detect_install_mode(entry),
                "reason": "; ".join(reasons),
            })
    found.extend(_detect_corrupt_plugins(plugins_dir))
    return found


def _collect_status(repo_dir: Path, plugins_dir: Path) -> dict[str, Any]:
    plugin_root = find_plugin_root().resolve()
    upstream_version = get_plugin_version(plugin_root)
    installed_path = plugins_dir / "fractalpus"
    install_mode = _detect_install_mode(installed_path)
    install_target = _read_link_target(installed_path) if install_mode in ("junction", "symlink") else None
    installed_version = _read_version_from_plugin_json(installed_path) if install_mode != "not_installed" else None

    up_to_date = False
    if install_mode in ("junction", "symlink") and install_target:
        target_path = Path(install_target)
        if not target_path.is_absolute():
            target_path = installed_path.parent / target_path
        if _same_path(target_path, plugin_root):
            up_to_date = True
        else:
            up_to_date = installed_version is not None and installed_version == upstream_version
    elif install_mode == "copy":
        up_to_date = installed_version is not None and installed_version == upstream_version

    # Repo status
    repo_cfg_path: Path | None = None
    for rel in (".ops/fractalpus.json", ".ops/ORG_CONFIG.json"):
        cand = repo_dir / rel
        if cand.is_file():
            repo_cfg_path = cand
            break
    repo_schema_version: str | None = None
    if repo_cfg_path is not None:
        try:
            rcfg = _read_json(repo_cfg_path)
            raw_sv = rcfg.get("schema_version")
            if raw_sv is not None and str(raw_sv).strip():
                repo_schema_version = str(raw_sv).strip()
        except Exception:
            repo_schema_version = None

    has_legacy_org_config = (repo_dir / ".ops" / "ORG_CONFIG.json").is_file()
    has_local_override = (repo_dir / ".ops" / "fractalpus.local.json").is_file()
    legacy_plugins = _detect_legacy_plugins(plugins_dir)
    effective_cfg = _load_effective_config(repo_dir=repo_dir)
    role_overrides = _get_resolved_role_overrides(effective_cfg)

    return {
        "plugin_root": str(plugin_root),
        "upstream_version": upstream_version,
        "installed_path": str(installed_path),
        "install_mode": install_mode,
        "install_target": install_target,
        "installed_version": installed_version,
        "up_to_date": up_to_date,
        "role_overrides": role_overrides,
        "repo": {
            "path": str(repo_dir),
            "repo_config_path": str(repo_cfg_path) if repo_cfg_path else None,
            "repo_schema_version": repo_schema_version,
            "has_legacy_org_config": has_legacy_org_config,
            "has_local_override": has_local_override,
        },
        "legacy_plugins": legacy_plugins,
    }


def cmd_status(args: argparse.Namespace) -> int:
    _sr_mod = _import_fractalpus_module("status_reader")
    format_dad = _sr_mod.format_dad
    read_status = _sr_mod.read_status

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    plugins_dir = Path(args.plugins_dir).expanduser().resolve() if args.plugins_dir else _default_plugins_parent_dir()
    info = _collect_status(repo_dir=repo_dir, plugins_dir=plugins_dir)
    v3_status = read_status(repo_dir)
    info["status_reader"] = v3_status
    info["read_ms"] = v3_status.get("read_ms")
    info["schema_version"] = v3_status.get("schema_version")
    if args.json:
        print(json.dumps(info, indent=2))
        return 0

    print(format_dad(v3_status))
    print("Fractalpus Status:")
    print(f"  plugin_root       : {info['plugin_root']}")
    print(f"  upstream_version  : {info['upstream_version']}")
    print(f"  installed_path    : {info['installed_path']}")
    print(f"  install_mode      : {info['install_mode']}")
    if info["install_target"]:
        print(f"  install_target    : {info['install_target']}")
    print(f"  installed_version : {info['installed_version'] or '(none)'}")
    print(f"  up_to_date        : {'yes' if info['up_to_date'] else 'no'}")
    repo = info["repo"]
    print("Repo:")
    print(f"  path              : {repo['path']}")
    print(f"  config_path       : {repo['repo_config_path'] or '(none)'}")
    print(f"  schema_version    : {repo['repo_schema_version'] or '(unspecified)'}")
    print(f"  legacy_org_config : {'yes' if repo['has_legacy_org_config'] else 'no'}")
    print(f"  local_override    : {'yes' if repo['has_local_override'] else 'no'}")
    legacy = info["legacy_plugins"]
    if legacy:
        print(f"Legacy / Conflicting Plugins ({len(legacy)}):")
        for item in legacy:
            print(f"  - {item['name']} ({item['install_mode']}) - {item['reason']}")
    else:
        print("Legacy / Conflicting Plugins: (none)")
    role_overrides = info.get("role_overrides") or {}
    if role_overrides:
        print("Role overrides:")
        for role, model in role_overrides.items():
            print(f"  {role:18s}-> {model}")
    else:
        print("Role overrides: (none)")
    return 0


MIGRATION_NOTE_V1_2 = (
    "Note (v1.1 -> v1.2+): legacy scripts/org_bus.py & scripts/gh_board.py "
    "were replaced by native 'fractalpus bus' & 'fractalpus board'."
)


def _cleanup_stale_plugin_temp_dirs(plugins_dir: Path) -> list[str]:
    """Remove leftover `~-*` staging/temp directories in `plugins_dir`."""
    removed: list[str] = []
    if not plugins_dir.is_dir():
        return removed
    for entry in plugins_dir.iterdir():
        if entry.name.startswith("~-") and entry.is_dir():
            try:
                _win_retry_os_op(shutil.rmtree, entry)
                removed.append(str(entry))
            except OSError:
                pass
    return removed


def _win_retry_os_op(fn: Any, *args: Any, retries: int = 5, delay: float = 0.05, **kwargs: Any) -> Any:
    """Retry transient Windows file-lock/PermissionError operations."""
    last_exc: BaseException | None = None
    for attempt in range(max(1, retries)):
        try:
            return fn(*args, **kwargs)
        except PermissionError as exc:
            last_exc = exc
            if attempt + 1 >= retries:
                raise
            time.sleep(delay * (attempt + 1))
    if last_exc is not None:
        raise last_exc


def _refresh_plugin_install(
    *,
    plugin_root: Path,
    plugins_dir: Path,
    mode: str,
    dry_run: bool,
) -> dict[str, Any]:
    """Refresh `<plugins_dir>/fractalpus` unless already a live link pointing at `plugin_root`."""
    if not dry_run:
        _cleanup_stale_plugin_temp_dirs(plugins_dir)
    installed_path = plugins_dir / "fractalpus"
    mode_before = _detect_install_mode(installed_path)
    target_before = _read_link_target(installed_path) if mode_before in ("junction", "symlink") else None
    upstream_version = get_plugin_version(plugin_root)
    version_before = _read_version_from_plugin_json(installed_path) if mode_before != "not_installed" else None

    report: dict[str, Any] = {
        "status": "up_to_date",
        "changed": False,
        "dry_run": bool(dry_run),
        "plugin_root": str(plugin_root),
        "installed_path": str(installed_path),
        "requested_mode": mode,
        "install_mode_before": mode_before,
        "install_mode_after": mode_before,
        "install_target_before": target_before,
        "install_target_after": target_before,
        "version_before": version_before,
        "version_after": version_before,
        "reason": "",
    }

    if mode_before == "copy" and not _is_managed_install_target(installed_path):
        report["status"] = "error"
        report["changed"] = False
        report["reason"] = (
            f"refusing to replace unmanaged target (not a symlink/junction, missing valid "
            f"plugin.json with name='fractalpus', and missing {_INSTALL_MARKER_FILE}): {installed_path}"
        )
        return report

    if mode_before in ("junction", "symlink") and target_before:
        target_path = Path(target_before)
        if not target_path.is_absolute():
            target_path = installed_path.parent / target_path
        if _same_path(target_path, plugin_root) and installed_path.exists():
            mode_matches = (
                mode == "link"
                or mode == mode_before
            )
            if mode_matches:
                report["status"] = "up_to_date"
                report["changed"] = False
                report["version_after"] = upstream_version
                report["reason"] = f"live {mode_before} already points to {plugin_root}"
                return report

    is_missing = mode_before == "not_installed"
    if mode_before == "copy":
        plan_reason = f"refresh copy install at {installed_path} using mode={mode}"
    elif is_missing:
        plan_reason = f"install plugin into {installed_path} using mode={mode}"
    else:
        plan_reason = (
            f"relink {mode_before} pointing to {target_before or '(unknown)'} "
            f"-> {plugin_root} using mode={mode}"
        )

    if dry_run:
        report["status"] = "planned_install" if is_missing else "planned_refresh"
        report["changed"] = True
        report["install_mode_after"] = mode
        report["install_target_after"] = str(plugin_root) if mode in ("link", "symlink", "junction") else None
        report["version_after"] = upstream_version
        report["reason"] = plan_reason
        return report

    ok, actual_mode, msg = _install_plugin_target(plugin_root, installed_path, mode, force=True)
    if not ok:
        report["status"] = "error"
        report["changed"] = False
        report["reason"] = msg
        return report

    target_after = _read_link_target(installed_path) if actual_mode in ("junction", "symlink") else None
    report["status"] = "installed" if is_missing else "refreshed"
    report["changed"] = True
    report["install_mode_after"] = actual_mode
    report["install_target_after"] = target_after
    report["version_after"] = _read_version_from_plugin_json(installed_path) or upstream_version
    if mode_before == "copy" and actual_mode == "copy":
        report["reason"] = f"refreshed copy install from {plugin_root}"
    else:
        report["reason"] = msg
    return report


_DEFAULT_GITHUB_REPO = "josh-p-dev/Fractalpus"
_SHA_HEX_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_WIN_EXE_LOCK_HINT = (
    "Run 'python -m fractalpus upgrade --from-github ...' on Windows "
    "to avoid locking fractalpus.exe."
)


def _is_windows() -> bool:
    """Return True when running on Windows."""
    return os.name == "nt"


def _format_win_pip_lock_hint(detail: str) -> str:
    """Return an actionable hint if pip failed on Windows due to a locked fractalpus.exe."""
    if not _is_windows():
        return ""
    low = (detail or "").lower()
    is_lock = (
        "winerror 32" in low
        or "being used by another process" in low
        or "access is denied" in low
        or "winerror 5" in low
    )
    if is_lock and ("fractalpus.exe" in low or "winerror 32" in low):
        return _WIN_EXE_LOCK_HINT
    return ""


def _resolve_github_ref(repo_slug: str, ref: str, *, timeout: int = 10) -> dict[str, Any]:
    """Resolve a GitHub branch, tag, or commit SHA via GitHub API with git ls-remote fallback."""
    import urllib.error
    import urllib.parse
    import urllib.request

    repo_clean = repo_slug.strip()
    ref_clean = ref.strip()
    if not repo_clean or not ref_clean:
        return {
            "ok": False,
            "error": "repo_slug and ref must be non-empty",
            "repo": repo_clean,
            "ref": ref_clean,
            "commit_sha": None,
        }

    api_error = ""
    api_url = f"https://api.github.com/repos/{repo_clean}/commits/{urllib.parse.quote(ref_clean, safe='')}"
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "fractalpus-cli",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_body = resp.read().decode("utf-8")
        data = json.loads(raw_body)
        sha = str(data.get("sha") or "").strip() if isinstance(data, dict) else ""
        if _SHA_HEX_RE.match(sha):
            return {
                "ok": True,
                "repo": repo_clean,
                "ref": ref_clean,
                "commit_sha": sha.lower(),
                "source": "github_api",
            }
        api_error = "GitHub API response missing valid 40-char commit sha"
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
        api_error = str(exc)

    try:
        proc = subprocess.run(
            ["git", "ls-remote", f"https://github.com/{repo_clean}.git", ref_clean],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "error": f"github_api: {api_error}; git_ls_remote: {exc}",
            "repo": repo_clean,
            "ref": ref_clean,
            "commit_sha": None,
        }

    if proc.returncode == 0:
        parsed_rows: list[tuple[str, str]] = []
        for line in proc.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and _SHA_HEX_RE.match(parts[0]):
                parsed_rows.append((parts[0].lower(), parts[1]))
        if parsed_rows:
            preferred = (
                f"refs/tags/{ref_clean}^{{}}",
                f"refs/heads/{ref_clean}",
                f"refs/tags/{ref_clean}",
                ref_clean,
            )
            chosen_sha = parsed_rows[0][0]
            for target_ref in preferred:
                for row_sha, row_ref in parsed_rows:
                    if row_ref == target_ref:
                        chosen_sha = row_sha
                        break
                else:
                    continue
                break
            return {
                "ok": True,
                "repo": repo_clean,
                "ref": ref_clean,
                "commit_sha": chosen_sha,
                "source": "git_ls_remote",
            }
        ls_detail = f"no matching ref {ref_clean!r}"
    else:
        ls_detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"

    return {
        "ok": False,
        "error": f"github_api: {api_error}; git_ls_remote: {ls_detail}",
        "repo": repo_clean,
        "ref": ref_clean,
        "commit_sha": None,
    }


_PIP_RESOLVED_COMMIT_RE = re.compile(r"Resolved\s+\S+\s+to\s+commit\s+([0-9a-fA-F]{40})")


def _extract_resolved_commit_sha(pip_detail: str) -> str | None:
    """Extract the 40-char commit SHA resolved by pip for a git+https install, if present."""
    matches = _PIP_RESOLVED_COMMIT_RE.findall(pip_detail or "")
    if not matches:
        return None
    return matches[-1].lower()


def _pip_install_from_github(
    package_spec: str,
    *,
    force_reinstall: bool = False,
) -> tuple[bool, str]:
    """Install/upgrade Fractalpus from a GitHub VCS spec using the active Python interpreter."""
    cmd = [sys.executable, "-m", "pip", "install", "--upgrade"]
    if force_reinstall:
        cmd.extend(["--force-reinstall", "--no-deps"])
    cmd.append(package_spec)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    detail = f"{proc.stdout}\n{proc.stderr}".strip()
    return proc.returncode == 0, detail


def _run_doctor_subprocess(
    repo_dir: Path,
    plugins_dir: Path,
    *,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Run `fractalpus doctor --json` in a fresh Python subprocess so metadata caches are unpolluted."""
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "doctor",
        "--repo",
        str(repo_dir),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "checks": [{"name": "doctor_subprocess", "status": "fail", "detail": str(exc)}],
        }
    stdout = (proc.stdout or "").strip()
    if not stdout:
        detail = (proc.stderr or "").strip() or f"empty stdout (rc={proc.returncode})"
        return {
            "ok": False,
            "checks": [{"name": "doctor_subprocess", "status": "fail", "detail": detail}],
        }
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "checks": [
                {
                    "name": "doctor_subprocess",
                    "status": "fail",
                    "detail": f"invalid JSON from doctor subprocess (rc={proc.returncode}): {exc}",
                }
            ],
        }
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "checks": [
                {
                    "name": "doctor_subprocess",
                    "status": "fail",
                    "detail": f"unexpected JSON payload type from doctor subprocess: {type(payload).__name__}",
                }
            ],
        }
    return payload


def _resolve_upgrade_mode(
    requested_mode: str | None,
    *,
    plugin_root: Path,
    from_github: bool,
    existing_mode: str | None = None,
) -> str:
    if requested_mode is not None:
        return requested_mode
    if existing_mode == "copy":
        return "copy"
    if from_github and plugin_root.name == "_plugin_root":
        return "copy"
    return "link"


def _migration_report_has_error(mig_report: dict[str, Any] | None) -> bool:
    """Return True if a migrations.run_repo_upgrade report indicates an error."""
    if not isinstance(mig_report, dict):
        return False
    if mig_report.get("status") == "error":
        return True
    cfg_rep = mig_report.get("config")
    if isinstance(cfg_rep, dict) and cfg_rep.get("status") == "error":
        return True
    agents_rep = mig_report.get("agents_md")
    if isinstance(agents_rep, dict) and agents_rep.get("status") == "error":
        return True
    return False


def _read_repo_schema_version(repo_dir: Path) -> str:
    """Read schema_version from .ops/fractalpus.json (default '1.0')."""
    cfg_path = repo_dir / ".ops" / "fractalpus.json"
    if cfg_path.is_file():
        try:
            data = _read_json(cfg_path)
            sv = str(data.get("schema_version") or "").strip()
            if sv:
                return sv
        except Exception:
            pass
    return "1.0"


def _sync_repo_lockfile(
    repo_dir: Path,
    plugin_root: Path,
    *,
    extra_fields: dict[str, Any] | None = None,
) -> tuple[Path, bool]:
    """Atomically write/update .ops/fractalpus.lock.json when semantic fields change.

    Returns ``(lock_path, written)``.
    """
    lock_path = repo_dir / ".ops" / "fractalpus.lock.json"
    existing: dict[str, Any] = {}
    existing_valid = False
    if lock_path.is_file():
        try:
            loaded = _read_json(lock_path)
            if isinstance(loaded, dict):
                existing = loaded
                existing_valid = True
        except Exception:
            existing = {}
            existing_valid = False
    payload = dict(existing)
    if extra_fields:
        for key, value in extra_fields.items():
            if key != "updated_utc":
                payload[key] = value
    payload["schema_version"] = _read_repo_schema_version(repo_dir)
    payload["installed_version"] = get_plugin_version(plugin_root)
    if existing_valid:
        semantic_existing = {k: v for k, v in existing.items() if k != "updated_utc"}
        semantic_next = {k: v for k, v in payload.items() if k != "updated_utc"}
        if semantic_existing == semantic_next:
            return lock_path, False
    if extra_fields and "updated_utc" in extra_fields:
        payload["updated_utc"] = extra_fields["updated_utc"]
    else:
        payload["updated_utc"] = (
            _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
    _atomic_write_json(lock_path, payload)
    return lock_path, True


def _try_prune_cards() -> dict[str, Any] | None:
    """Invoke org_bus.prune_cards (if available) to backfill retired shift cards."""
    org_bus_mod = _load_script_module("org_bus")
    if org_bus_mod is None:
        return None
    fn = getattr(org_bus_mod, "prune_cards", None)
    if not callable(fn):
        fn = getattr(org_bus_mod, "prune-cards", None)
    if not callable(fn):
        return None
    try:
        res = fn()
        return res if isinstance(res, dict) else {"ok": True, "result": res}
    except Exception:
        return None


def _collect_modified_files(
    mig_report: dict[str, Any] | None,
    *,
    lockfile_written: bool = False,
) -> list[str]:
    """Return crisp list of repo-relative files modified by upgrade."""
    modified: list[str] = []
    if isinstance(mig_report, dict):
        cfg_rep = mig_report.get("config")
        if isinstance(cfg_rep, dict) and cfg_rep.get("changed"):
            modified.append(".ops/fractalpus.json")
        if lockfile_written:
            modified.append(".ops/fractalpus.lock.json")
        agents_rep = mig_report.get("agents_md")
        if isinstance(agents_rep, dict) and agents_rep.get("changed"):
            modified.append("AGENTS.md")
    elif lockfile_written:
        modified.append(".ops/fractalpus.lock.json")
    return modified


_WHEEL_ASSET_RE = re.compile(r"^fractalpus-[^-]+-py3-none-any\.whl$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _resolve_verified_release_wheel_spec(
    repo_slug: str,
    ref: str,
    *,
    dry_run: bool = False,
    timeout: int = 15,
) -> dict[str, Any]:
    """Resolve a GitHub release tag to a SHA256-verified wheel spec, or fall back to git+https."""
    import hashlib
    import hmac
    import urllib.error
    import urllib.parse
    import urllib.request

    fallback: dict[str, Any] = {
        "ok": True,
        "package_spec": f"fractalpus @ git+https://github.com/{repo_slug}.git@{ref}",
        "wheel_sha256_verified": False,
        "install_source": "git+https",
        "temp_dir": None,
    }
    if not ref or ref in {"main", "master"} or _SHA_HEX_RE.match(ref):
        return fallback

    api_url = (
        f"https://api.github.com/repos/{repo_slug}/releases/tags/"
        f"{urllib.parse.quote(ref, safe='')}"
    )
    req = urllib.request.Request(
        api_url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "fractalpus-cli",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            release_data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        return fallback

    if not isinstance(release_data, dict):
        return fallback
    assets = release_data.get("assets")
    if not isinstance(assets, list):
        return fallback

    wheel_name = ""
    wheel_url = ""
    sums_url = ""
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = str(asset.get("browser_download_url") or "").strip()
        if not name or not url:
            continue
        if not wheel_url and _WHEEL_ASSET_RE.match(name):
            wheel_name = name
            wheel_url = url
        elif not sums_url and name == "SHA256SUMS.txt":
            sums_url = url

    if not wheel_url or not sums_url:
        return fallback

    try:
        sums_req = urllib.request.Request(sums_url, headers={"User-Agent": "fractalpus-cli"})
        with urllib.request.urlopen(sums_req, timeout=timeout) as resp:
            sums_text = resp.read().decode("utf-8")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        return fallback

    expected = ""
    for line in sums_text.splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        digest, fname = parts[0], parts[1].lstrip("*")
        if fname == wheel_name and _SHA256_HEX_RE.match(digest):
            expected = digest.lower()
            break

    if not expected:
        return fallback

    if dry_run:
        return {
            "ok": True,
            "package_spec": wheel_url,
            "wheel_sha256_verified": False,
            "install_source": "release_wheel",
            "temp_dir": None,
        }

    tmp_dir = tempfile.TemporaryDirectory(prefix="fractalpus-whl-")
    try:
        whl_req = urllib.request.Request(wheel_url, headers={"User-Agent": "fractalpus-cli"})
        with urllib.request.urlopen(whl_req, timeout=timeout) as resp:
            wheel_bytes = resp.read()
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError):
        tmp_dir.cleanup()
        return fallback

    actual = hashlib.sha256(wheel_bytes).hexdigest().lower()
    if not hmac.compare_digest(actual, expected):
        tmp_dir.cleanup()
        return {
            "ok": False,
            "package_spec": wheel_url,
            "wheel_sha256_verified": False,
            "install_source": "release_wheel",
            "temp_dir": None,
            "error": f"SHA256 mismatch for {wheel_name}: expected {expected}, got {actual}",
        }

    whl_path = Path(tmp_dir.name) / wheel_name
    whl_path.write_bytes(wheel_bytes)
    return {
        "ok": True,
        "package_spec": str(whl_path),
        "wheel_sha256_verified": True,
        "install_source": "release_wheel",
        "temp_dir": tmp_dir,
    }


def _cmd_upgrade_from_github(args: argparse.Namespace, *, plugins_dir: Path) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    repo_slug = os.environ.get("FRACTALPUS_GITHUB_REPO", "").strip() or _DEFAULT_GITHUB_REPO
    ref = str(getattr(args, "ref", "main") or "main").strip() or "main"
    dry_run = bool(args.dry_run)
    auto_upgrade = bool(getattr(args, "auto_upgrade", False))
    all_repos = bool(getattr(args, "all_repos", False))
    lock_path = repo_dir / ".ops" / "fractalpus.lock.json"

    resolved = _resolve_github_ref(repo_slug, ref)
    if not resolved.get("ok"):
        err_msg = str(resolved.get("error") or f"failed to resolve {repo_slug}@{ref}")
        payload_err: dict[str, Any] = {
            "repo_dir": str(repo_dir),
            "from_github": True,
            "auto_upgrade": auto_upgrade,
            "dry_run": dry_run,
            "status": "error",
            "changed": False,
            "repo": repo_slug,
            "ref": ref,
            "commit_sha": None,
            "lockfile_path": str(lock_path),
            "lockfile_written": False,
            "pip": {"ok": False, "skipped": True, "detail": "ref resolution failed"},
            "doctor": {"ok": False, "skipped": True, "checks": []},
            "error": err_msg,
        }
        if args.json:
            print(json.dumps(payload_err, indent=2))
        else:
            print(f"error: failed to resolve {repo_slug}@{ref}: {err_msg}", file=sys.stderr)
        return 1

    commit_sha = str(resolved["commit_sha"])
    prev_lock: dict[str, Any] = {}
    if lock_path.is_file():
        try:
            prev_lock = _read_json(lock_path)
        except Exception:
            prev_lock = {}
    prev_sha = str(prev_lock.get("commit_sha") or "").strip() or None
    prev_ref = str(prev_lock.get("ref") or "").strip() or None
    previous_version = get_plugin_version()
    wheel_res = _resolve_verified_release_wheel_spec(repo_slug, ref, dry_run=dry_run)
    if not wheel_res.get("ok"):
        err_msg = str(wheel_res.get("error") or f"wheel verification failed for {repo_slug}@{ref}")
        payload_whl_err: dict[str, Any] = {
            "repo_dir": str(repo_dir),
            "from_github": True,
            "auto_upgrade": auto_upgrade,
            "dry_run": dry_run,
            "status": "error",
            "changed": False,
            "repo": repo_slug,
            "ref": ref,
            "commit_sha": commit_sha,
            "previous_commit_sha": prev_sha,
            "previous_version": previous_version,
            "installed_version": previous_version,
            "package_spec": wheel_res.get("package_spec", ""),
            "wheel_sha256_verified": False,
            "install_source": "release_wheel",
            "lockfile_path": str(lock_path),
            "lockfile_written": False,
            "pip": {"ok": False, "skipped": True, "detail": "wheel SHA256 verification failed"},
            "doctor": {"ok": False, "skipped": True, "checks": []},
            "error": err_msg,
        }
        if args.json:
            print(json.dumps(payload_whl_err, indent=2))
        else:
            print(f"error: {err_msg}", file=sys.stderr)
        return 1
    package_spec = str(wheel_res["package_spec"])
    wheel_sha256_verified = bool(wheel_res.get("wheel_sha256_verified", False))
    install_source = str(wheel_res.get("install_source") or "git+https")
    wheel_tmp_dir = wheel_res.get("temp_dir")
    force_flag = bool(getattr(args, "force", False))
    changed = (not lock_path.is_file()) or (prev_sha != commit_sha) or (prev_ref != ref)
    need_force_reinstall = bool(changed or force_flag)
    existing_mode = _detect_install_mode(plugins_dir / "fractalpus")

    if dry_run:
        plugin_root = find_plugin_root().resolve()
        effective_mode = _resolve_upgrade_mode(
            args.mode,
            plugin_root=plugin_root,
            from_github=True,
            existing_mode=existing_mode,
        )
        plugin_report = _refresh_plugin_install(
            plugin_root=plugin_root,
            plugins_dir=plugins_dir,
            mode=effective_mode,
            dry_run=True,
        )
        payload_dry: dict[str, Any] = {
            "repo_dir": str(repo_dir),
            "from_github": True,
            "auto_upgrade": auto_upgrade,
            "dry_run": True,
            "status": "planned_upgrade" if changed else "up_to_date",
            "changed": changed,
            "repo": repo_slug,
            "ref": ref,
            "commit_sha": commit_sha,
            "previous_commit_sha": prev_sha,
            "previous_version": previous_version,
            "installed_version": previous_version,
            "package_spec": package_spec,
            "wheel_sha256_verified": wheel_sha256_verified,
            "install_source": install_source,
            "lockfile_path": str(lock_path),
            "lockfile_written": False,
            "pip": {
                "ok": True,
                "skipped": True,
                "force_reinstall": need_force_reinstall,
                "detail": "dry-run",
            },
            "plugin_refresh": plugin_report,
            "migration_note": MIGRATION_NOTE_V1_2,
            "doctor": {"ok": True, "skipped": True, "checks": []},
        }
        if args.json:
            print(json.dumps(payload_dry, indent=2))
        else:
            print("Fractalpus Upgrade --from-github (dry-run):")
            print(f"  status   : {payload_dry['status']}")
            print(f"  repo     : {repo_slug}@{ref} -> {commit_sha}")
            print(f"  spec     : {package_spec}")
            print(f"  plugin   : [{plugin_report['status']}] {plugin_report['reason']}")
            print(f"  lockfile : {lock_path} (not written in dry-run)")
            print(f"  {MIGRATION_NOTE_V1_2}")
        return 0

    try:
        from upgrade_lock import UpgradeLockError, acquire_upgrade_lock, cleanup_pip_debris
    except ImportError:
        from scripts.upgrade_lock import UpgradeLockError, acquire_upgrade_lock, cleanup_pip_debris

    try:
        with acquire_upgrade_lock():
            cleanup_pip_debris()
            if need_force_reinstall:
                try:
                    pip_ok, pip_detail = _pip_install_from_github(package_spec, force_reinstall=True)
                except TypeError:
                    pip_ok, pip_detail = _pip_install_from_github(package_spec)
            else:
                pip_ok, pip_detail = _pip_install_from_github(package_spec)
    except UpgradeLockError as exc:
        if wheel_tmp_dir is not None:
            wheel_tmp_dir.cleanup()
        err_msg = str(exc)
        payload_lock_err: dict[str, Any] = {
            "repo_dir": str(repo_dir),
            "from_github": True,
            "auto_upgrade": auto_upgrade,
            "dry_run": False,
            "status": "error",
            "changed": False,
            "repo": repo_slug,
            "ref": ref,
            "commit_sha": commit_sha,
            "previous_commit_sha": prev_sha,
            "previous_version": previous_version,
            "installed_version": previous_version,
            "package_spec": package_spec,
            "wheel_sha256_verified": wheel_sha256_verified,
            "install_source": install_source,
            "lockfile_path": str(lock_path),
            "lockfile_written": False,
            "pip": {"ok": False, "skipped": True, "detail": err_msg},
            "doctor": {"ok": False, "skipped": True, "checks": []},
            "error": err_msg,
        }
        if args.json:
            print(json.dumps(payload_lock_err, indent=2))
        else:
            print(f"error: {err_msg}", file=sys.stderr)
        return 1
    finally:
        if wheel_tmp_dir is not None:
            wheel_tmp_dir.cleanup()
    if not pip_ok:
        win_hint = _format_win_pip_lock_hint(pip_detail)
        err_msg = f"pip install failed: {pip_detail}"
        if win_hint:
            err_msg = f"{err_msg}\n{win_hint}"
        payload_pip_err: dict[str, Any] = {
            "repo_dir": str(repo_dir),
            "from_github": True,
            "auto_upgrade": auto_upgrade,
            "dry_run": False,
            "status": "error",
            "changed": False,
            "repo": repo_slug,
            "ref": ref,
            "commit_sha": commit_sha,
            "previous_commit_sha": prev_sha,
            "previous_version": previous_version,
            "installed_version": previous_version,
            "package_spec": package_spec,
            "wheel_sha256_verified": wheel_sha256_verified,
            "install_source": install_source,
            "lockfile_path": str(lock_path),
            "lockfile_written": False,
            "pip": {
                "ok": False,
                "skipped": False,
                "force_reinstall": need_force_reinstall,
                "detail": pip_detail,
            },
            "doctor": {"ok": False, "skipped": True, "checks": []},
            "error": err_msg,
        }
        if win_hint:
            payload_pip_err["hint"] = win_hint
        if args.json:
            print(json.dumps(payload_pip_err, indent=2))
        else:
            print(f"error: pip install failed for {package_spec}: {pip_detail}", file=sys.stderr)
            if win_hint:
                print(win_hint, file=sys.stderr)
        return 1

    if install_source == "git+https":
        resolved_pip_sha = _extract_resolved_commit_sha(pip_detail)
        if resolved_pip_sha and resolved_pip_sha != commit_sha:
            commit_sha = resolved_pip_sha
            changed = (not lock_path.is_file()) or (prev_sha != commit_sha) or (prev_ref != ref)

    importlib.invalidate_caches()
    plugin_root = find_plugin_root().resolve()
    effective_mode = _resolve_upgrade_mode(
        args.mode,
        plugin_root=plugin_root,
        from_github=True,
        existing_mode=existing_mode,
    )
    plugin_report = _refresh_plugin_install(
        plugin_root=plugin_root,
        plugins_dir=plugins_dir,
        mode=effective_mode,
        dry_run=False,
    )
    if plugin_report.get("status") == "error":
        payload_refresh_err: dict[str, Any] = {
            "repo_dir": str(repo_dir),
            "from_github": True,
            "auto_upgrade": auto_upgrade,
            "dry_run": False,
            "status": "error",
            "changed": False,
            "repo": repo_slug,
            "ref": ref,
            "commit_sha": commit_sha,
            "previous_commit_sha": prev_sha,
            "previous_version": previous_version,
            "installed_version": get_plugin_version(plugin_root),
            "package_spec": package_spec,
            "wheel_sha256_verified": wheel_sha256_verified,
            "install_source": install_source,
            "lockfile_path": str(lock_path),
            "lockfile_written": False,
            "pip": {
                "ok": True,
                "skipped": False,
                "force_reinstall": need_force_reinstall,
                "detail": pip_detail,
            },
            "plugin_refresh": plugin_report,
            "doctor": {"ok": False, "skipped": True, "checks": []},
            "error": f"plugin refresh failed: {plugin_report.get('reason', '')}",
        }
        if args.json:
            print(json.dumps(payload_refresh_err, indent=2))
        else:
            print(f"error: plugin refresh failed: {plugin_report.get('reason', '')}", file=sys.stderr)
        return 1

    migrations_mod = _try_load_migrations_module()
    installed_version = get_plugin_version(plugin_root)
    now_iso = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    base_lock_fields: dict[str, Any] = {
        "repo": repo_slug,
        "ref": ref,
        "commit_sha": commit_sha,
        "previous_version": previous_version,
        "installed_version": installed_version,
        "package_spec": package_spec,
        "updated_utc": now_iso,
    }

    if all_repos:
        list_fn = getattr(migrations_mod, "list_fleet_repos", None) if migrations_mod is not None else None
        if not callable(list_fn):
            msg = "fleet registry helpers unavailable in scripts/migrations.py"
            if args.json:
                print(json.dumps({"all_repos": True, "from_github": True, "dry_run": False, "error": msg}, indent=2))
            else:
                print(f"error: {msg}", file=sys.stderr)
            return 1
        try:
            fleet = list_fn()
        except ValueError as exc:
            if args.json:
                print(
                    json.dumps(
                        {
                            "all_repos": True,
                            "from_github": True,
                            "dry_run": False,
                            "plugin_refresh": plugin_report,
                            "error": str(exc),
                            "repos": [],
                            "summary": {"total": 0, "upgraded": 0, "unchanged": 0, "missing": 0, "errors": 1},
                        },
                        indent=2,
                    )
                )
            else:
                print(f"error: {exc}", file=sys.stderr)
            return 1

        repo_results: list[dict[str, Any]] = []
        upgraded_count = 0
        unchanged_count = 0
        missing_count = 0
        error_count = 0

        for entry in fleet.get("repos") or []:
            entry_path_str = str(entry.get("path") or "")
            entry_path = Path(entry_path_str)
            entry_name = str(entry.get("name") or entry_path.name)
            if not entry.get("exists", entry_path.is_dir()):
                repo_results.append({
                    "path": entry_path_str,
                    "name": entry_name,
                    "status": "missing",
                    "changed": False,
                    "lockfile_written": False,
                })
                missing_count += 1
                continue
            try:
                rep = migrations_mod.run_repo_upgrade(
                    repo_dir=entry_path,
                    plugin_root=plugin_root,
                    dry_run=False,
                    migrate_legacy=bool(args.migrate_legacy),
                    plugins_dir=plugins_dir,
                )
            except Exception as exc:
                repo_results.append({
                    "path": entry_path_str,
                    "name": entry_name,
                    "status": "error",
                    "changed": False,
                    "lockfile_written": False,
                    "error": str(exc),
                })
                error_count += 1
                continue

            if _migration_report_has_error(rep):
                repo_results.append({
                    "path": entry_path_str,
                    "name": entry_name,
                    "status": "error",
                    "changed": bool(rep.get("changed")) if isinstance(rep, dict) else False,
                    "lockfile_written": False,
                    "report": rep,
                    "error": "repo migration failed",
                })
                error_count += 1
                continue

            _lock_path, repo_lockfile_written = _sync_repo_lockfile(
                entry_path, plugin_root, extra_fields=base_lock_fields
            )
            repo_changed = bool(rep.get("changed")) if isinstance(rep, dict) else False
            if repo_changed:
                status = "upgraded"
                upgraded_count += 1
            else:
                status = "unchanged"
                unchanged_count += 1
            repo_results.append({
                "path": entry_path_str,
                "name": entry_name,
                "status": status,
                "changed": repo_changed,
                "lockfile_written": repo_lockfile_written,
                "modified_files": _collect_modified_files(rep, lockfile_written=repo_lockfile_written),
                "report": rep,
            })

        payload_all_gh: dict[str, Any] = {
            "all_repos": True,
            "from_github": True,
            "auto_upgrade": auto_upgrade,
            "dry_run": False,
            "repo": repo_slug,
            "ref": ref,
            "commit_sha": commit_sha,
            "installed_version": installed_version,
            "package_spec": package_spec,
            "wheel_sha256_verified": wheel_sha256_verified,
            "install_source": install_source,
            "registry_path": fleet.get("registry_path"),
            "plugin_refresh": plugin_report,
            "migration_note": MIGRATION_NOTE_V1_2,
            "repos": repo_results,
            "summary": {
                "total": len(repo_results),
                "upgraded": upgraded_count,
                "unchanged": unchanged_count,
                "missing": missing_count,
                "errors": error_count,
            },
        }
        has_all_error = error_count > 0
        if args.json:
            print(json.dumps(payload_all_gh, indent=2))
        else:
            print("Fractalpus Upgrade --from-github --all-repos:")
            print(f"  repo     : {repo_slug}@{ref} -> {commit_sha}")
            print(f"  version  : {previous_version} -> {installed_version}")
            print(f"  plugin   : [{plugin_report['status']}] {plugin_report['reason']}")
            for item in repo_results:
                print(f"  - [{item['status']}] {item['name']} ({item['path']})")
            s = payload_all_gh["summary"]
            print(
                f"Summary: total={s['total']}, upgraded={s['upgraded']}, "
                f"unchanged={s['unchanged']}, missing={s['missing']}, errors={s['errors']}"
            )
            if s["missing"] > 0:
                print(
                    f"  Hint: prune {s['missing']} missing fleet entry(ies) with "
                    "'fractalpus fleet remove <name|path>'"
                )
        return 1 if has_all_error else 0

    mig_report: dict[str, Any] | None = None
    if migrations_mod is not None and callable(getattr(migrations_mod, "run_repo_upgrade", None)):
        mig_report = migrations_mod.run_repo_upgrade(
            repo_dir=repo_dir,
            plugin_root=plugin_root,
            dry_run=False,
            migrate_legacy=bool(args.migrate_legacy),
            plugins_dir=plugins_dir,
        )

    if _migration_report_has_error(mig_report):
        payload_mig_err: dict[str, Any] = {
            "repo_dir": str(repo_dir),
            "from_github": True,
            "auto_upgrade": auto_upgrade,
            "dry_run": False,
            "status": "error",
            "changed": bool(mig_report.get("changed")) if isinstance(mig_report, dict) else False,
            "repo": repo_slug,
            "ref": ref,
            "commit_sha": commit_sha,
            "previous_commit_sha": prev_sha,
            "previous_version": previous_version,
            "installed_version": installed_version,
            "package_spec": package_spec,
            "wheel_sha256_verified": wheel_sha256_verified,
            "install_source": install_source,
            "lockfile_path": str(lock_path),
            "lockfile_written": False,
            "pip": {
                "ok": True,
                "skipped": False,
                "force_reinstall": need_force_reinstall,
                "detail": pip_detail,
            },
            "plugin_refresh": plugin_report,
            "migrations": mig_report,
            "doctor": {"ok": False, "skipped": True, "checks": []},
            "error": "repo migration failed; lockfile was not written",
        }
        if args.json:
            print(json.dumps(payload_mig_err, indent=2))
        else:
            print("error: repo migration failed; lockfile was not written", file=sys.stderr)
        return 1

    _lock_path, lockfile_written = _sync_repo_lockfile(
        repo_dir, plugin_root, extra_fields=base_lock_fields
    )
    modified_files = _collect_modified_files(mig_report, lockfile_written=lockfile_written)

    doctor_result = _run_doctor_subprocess(repo_dir=repo_dir, plugins_dir=plugins_dir)
    doctor_ok = bool(doctor_result.get("ok"))
    any_changed = bool(
        changed or plugin_report.get("changed") or (mig_report and mig_report.get("changed"))
    )
    payload_live: dict[str, Any] = {
        "repo_dir": str(repo_dir),
        "from_github": True,
        "auto_upgrade": auto_upgrade,
        "dry_run": False,
        "status": "upgraded" if any_changed else "up_to_date",
        "changed": any_changed,
        "repo": repo_slug,
        "ref": ref,
        "commit_sha": commit_sha,
        "previous_commit_sha": prev_sha,
        "previous_version": previous_version,
        "installed_version": installed_version,
        "package_spec": package_spec,
        "wheel_sha256_verified": wheel_sha256_verified,
        "install_source": install_source,
        "lockfile_path": str(lock_path),
        "lockfile_written": lockfile_written,
        "modified_files": modified_files,
        "pip": {
            "ok": True,
            "skipped": False,
            "force_reinstall": need_force_reinstall,
            "detail": pip_detail,
        },
        "plugin_refresh": plugin_report,
        "migrations": mig_report,
        "migration_note": MIGRATION_NOTE_V1_2,
        "doctor": {
            "ok": doctor_ok,
            "skipped": False,
            "checks": doctor_result.get("checks", []),
        },
    }
    if args.json:
        print(json.dumps(payload_live, indent=2))
    else:
        print("Fractalpus Upgrade --from-github:")
        print(f"  status   : {payload_live['status']}")
        print(f"  repo     : {repo_slug}@{ref} -> {commit_sha}")
        print(f"  version  : {previous_version} -> {installed_version}")
        print(f"  plugin   : [{plugin_report['status']}] {plugin_report['reason']}")
        print(f"  lockfile : {'wrote' if lockfile_written else 'up_to_date'} {lock_path}")
        print(f"  doctor   : {'OK' if doctor_ok else 'FAIL'}")
        print(f"Modified files to commit: {', '.join(modified_files) if modified_files else '(none)'}")
        print(f"  {MIGRATION_NOTE_V1_2}")
    return 0 if doctor_ok else 1


_LATEST_RELEASE_API_URL = "https://api.github.com/repos/josh-p-dev/Fractalpus/releases/latest"


def _fetch_latest_github_release(api_url: str = _LATEST_RELEASE_API_URL, timeout: float = 10.0) -> dict[str, Any]:
    """Fetch latest GitHub release metadata (mockable for offline tests)."""
    import urllib.request

    req = urllib.request.Request(
        api_url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "fractalpus-cli"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_semver_tuple(version_str: str) -> tuple[int, ...]:
    cleaned = str(version_str or "").strip().lstrip("vV")
    parts: list[int] = []
    for seg in cleaned.split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        if digits:
            parts.append(int(digits))
        else:
            break
    return tuple(parts)


def _is_auto_upgrade_hook_enabled() -> bool:
    hooks_json = Path(__file__).resolve().parent.parent / "hooks" / "hooks.json"
    if not hooks_json.is_file():
        return False
    try:
        return "auto_upgrade" in hooks_json.read_text(encoding="utf-8")
    except OSError:
        return False


def cmd_upgrade(args: argparse.Namespace) -> int:
    plugins_dir = Path(args.plugins_dir).expanduser().resolve() if args.plugins_dir else _default_plugins_parent_dir()
    if getattr(args, "check", False):
        installed_version = get_plugin_version(find_plugin_root().resolve())
        try:
            release = _fetch_latest_github_release()
            latest_tag = str(release.get("tag_name") or "").strip()
            release_url = str(release.get("html_url") or "")
            update_available = bool(
                latest_tag and _parse_semver_tuple(latest_tag) > _parse_semver_tuple(installed_version)
            )
            payload = {
                "installed_version": installed_version,
                "latest_release": latest_tag,
                "update_available": update_available,
                "upgrade_command": "fractalpus upgrade --latest",
                "auto_upgrade_hook_enabled": _is_auto_upgrade_hook_enabled(),
                "release_url": release_url,
            }
            if getattr(args, "json", False):
                print(json.dumps(payload, indent=2))
            else:
                print(
                    f"installed={installed_version} latest={latest_tag} "
                    f"update_available={update_available} cmd={payload['upgrade_command']}"
                )
            return 0
        except Exception as exc:
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": str(exc), "installed_version": installed_version}, indent=2))
            else:
                print(f"error: failed to check latest release: {exc}", file=sys.stderr)
            return 1

    if getattr(args, "latest", False):
        installed_version = get_plugin_version(find_plugin_root().resolve())
        try:
            release = _fetch_latest_github_release()
            latest_tag = str(release.get("tag_name") or "").strip()
            if not latest_tag:
                raise RuntimeError("GitHub latest release response missing tag_name")
            installed_ver = _parse_semver_tuple(installed_version)
            latest_ver = _parse_semver_tuple(latest_tag)
            if installed_ver and latest_ver and latest_ver < installed_ver:
                if not getattr(args, "allow_downgrade", False):
                    msg = (
                        f"refusing to downgrade from installed {installed_version} to {latest_tag} "
                        "(pass --allow-downgrade to override)"
                    )
                    if getattr(args, "json", False):
                        print(
                            json.dumps(
                                {
                                    "ok": False,
                                    "error": msg,
                                    "installed_version": installed_version,
                                    "latest_release": latest_tag,
                                    "downgrade_refused": True,
                                },
                                indent=2,
                            )
                        )
                    else:
                        print(f"error: {msg}", file=sys.stderr)
                    return 1
            elif installed_ver and latest_ver and latest_ver == installed_ver:
                if getattr(args, "json", False):
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "up_to_date": True,
                                "installed_version": installed_version,
                                "latest_release": latest_tag,
                            },
                            indent=2,
                        )
                    )
                else:
                    print(f"already up to date (installed={installed_version} latest={latest_tag})")
                return 0
            args.ref = latest_tag
            args.from_github = True
        except Exception as exc:
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"error: failed to resolve latest release: {exc}", file=sys.stderr)
            return 1

    if getattr(args, "from_github", False) or getattr(args, "auto_upgrade", False):
        return _cmd_upgrade_from_github(args, plugins_dir=plugins_dir)

    plugin_root = find_plugin_root().resolve()
    existing_mode = _detect_install_mode(plugins_dir / "fractalpus")
    effective_mode = _resolve_upgrade_mode(
        args.mode,
        plugin_root=plugin_root,
        from_github=False,
        existing_mode=existing_mode,
    )

    migrations_mod = _try_load_migrations_module()
    if migrations_mod is None or not callable(getattr(migrations_mod, "run_repo_upgrade", None)):
        print("error: scripts/migrations.py is unavailable", file=sys.stderr)
        return 1

    if getattr(args, "all_repos", False):
        plugin_report = _refresh_plugin_install(
            plugin_root=plugin_root,
            plugins_dir=plugins_dir,
            mode=effective_mode,
            dry_run=bool(args.dry_run),
        )
        list_fn = getattr(migrations_mod, "list_fleet_repos", None)
        if not callable(list_fn):
            msg = "fleet registry helpers unavailable in scripts/migrations.py"
            if args.json:
                print(json.dumps({"all_repos": True, "dry_run": bool(args.dry_run), "error": msg}, indent=2))
            else:
                print(f"error: {msg}", file=sys.stderr)
            return 1
        try:
            fleet = list_fn()
        except ValueError as exc:
            if args.json:
                print(
                    json.dumps(
                        {
                            "all_repos": True,
                            "dry_run": bool(args.dry_run),
                            "plugin_refresh": plugin_report,
                            "error": str(exc),
                            "repos": [],
                            "summary": {
                                "total": 0,
                                "upgraded": 0,
                                "unchanged": 0,
                                "missing": 0,
                                "errors": 1,
                            },
                        },
                        indent=2,
                    )
                )
            else:
                print(f"error: {exc}", file=sys.stderr)
            return 1

        repo_results: list[dict[str, Any]] = []
        upgraded_count = 0
        unchanged_count = 0
        missing_count = 0
        error_count = 0

        for entry in fleet.get("repos") or []:
            entry_path_str = str(entry.get("path") or "")
            entry_path = Path(entry_path_str)
            entry_name = str(entry.get("name") or entry_path.name)
            if not entry.get("exists", entry_path.is_dir()):
                repo_results.append({
                    "path": entry_path_str,
                    "name": entry_name,
                    "status": "missing",
                    "changed": False,
                })
                missing_count += 1
                continue
            try:
                rep = migrations_mod.run_repo_upgrade(
                    repo_dir=entry_path,
                    plugin_root=plugin_root,
                    dry_run=bool(args.dry_run),
                    migrate_legacy=bool(args.migrate_legacy),
                    plugins_dir=plugins_dir,
                )
            except Exception as exc:
                repo_results.append({
                    "path": entry_path_str,
                    "name": entry_name,
                    "status": "error",
                    "changed": False,
                    "error": str(exc),
                })
                error_count += 1
                continue

            repo_has_error = (
                rep.get("config", {}).get("status") == "error"
                or rep.get("agents_md", {}).get("status") == "error"
            )
            repo_changed = bool(rep.get("changed"))
            if repo_has_error:
                status = "error"
                error_count += 1
            elif repo_changed:
                status = "upgraded"
                upgraded_count += 1
            else:
                status = "unchanged"
                unchanged_count += 1

            repo_results.append({
                "path": entry_path_str,
                "name": entry_name,
                "status": status,
                "changed": repo_changed,
                "report": rep,
            })

        payload_all: dict[str, Any] = {
            "all_repos": True,
            "dry_run": bool(args.dry_run),
            "registry_path": fleet.get("registry_path"),
            "plugin_refresh": plugin_report,
            "migration_note": MIGRATION_NOTE_V1_2,
            "repos": repo_results,
            "summary": {
                "total": len(repo_results),
                "upgraded": upgraded_count,
                "unchanged": unchanged_count,
                "missing": missing_count,
                "errors": error_count,
            },
        }
        has_all_error = error_count > 0 or plugin_report.get("status") == "error"
        if args.json:
            print(json.dumps(payload_all, indent=2))
            return 1 if has_all_error else 0

        mode_label = "Fractalpus Upgrade --all-repos (dry-run):" if args.dry_run else "Fractalpus Upgrade --all-repos:"
        print(mode_label)
        print(f"  plugin   : [{plugin_report['status']}] {plugin_report['reason']}")
        print(f"  registry : {payload_all['registry_path']}")
        print(f"Repos ({len(repo_results)}):")
        if not repo_results:
            print("  (no repositories registered)")
        for item in repo_results:
            print(f"  - [{item['status']}] {item['name']} ({item['path']})")
            if item.get("error"):
                print(f"      ! {item['error']}")
        s = payload_all["summary"]
        print(
            f"Summary: total={s['total']}, upgraded={s['upgraded']}, "
            f"unchanged={s['unchanged']}, missing={s['missing']}, errors={s['errors']}"
        )
        if s["missing"] > 0:
            print(
                f"  Hint: prune {s['missing']} missing fleet entry(ies) with "
                "'fractalpus fleet remove <name|path>'"
            )
        print(f"  {MIGRATION_NOTE_V1_2}")
        planned_changes = bool(plugin_report.get("changed") or upgraded_count > 0)
        print("Result:", "ERROR" if has_all_error else ("CHANGES PLANNED" if (args.dry_run and planned_changes) else "OK"))
        return 1 if has_all_error else 0

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    cfg_path = repo_dir / ".ops" / "fractalpus.json"
    cfg_existed = cfg_path.is_file()
    cfg_orig_bytes: bytes | None = None
    if not args.dry_run and cfg_existed:
        try:
            cfg_orig_bytes = cfg_path.read_bytes()
        except OSError:
            cfg_orig_bytes = None

    plugin_report = _refresh_plugin_install(
        plugin_root=plugin_root,
        plugins_dir=plugins_dir,
        mode=effective_mode,
        dry_run=bool(args.dry_run),
    )
    mig_report = migrations_mod.run_repo_upgrade(
        repo_dir=repo_dir,
        plugin_root=plugin_root,
        dry_run=bool(args.dry_run),
        migrate_legacy=bool(args.migrate_legacy),
        plugins_dir=plugins_dir,
    )

    lockfile_written = False
    lockfile_error: str | None = None
    if not args.dry_run and not _migration_report_has_error(mig_report):
        try:
            _lock_path, lockfile_written = _sync_repo_lockfile(repo_dir, plugin_root)
        except Exception as exc:
            lockfile_error = str(exc)
            # Roll back .ops/fractalpus.json so config & lockfile never drift apart.
            try:
                if cfg_orig_bytes is not None:
                    tmp_rb = cfg_path.with_suffix(".json.rollback.tmp")
                    tmp_rb.write_bytes(cfg_orig_bytes)
                    os.replace(tmp_rb, cfg_path)
                elif not cfg_existed and cfg_path.is_file():
                    cfg_path.unlink()
            except OSError:
                pass

    if not args.dry_run and lockfile_error is None:
        _try_prune_cards()

    if not args.dry_run and repo_dir.is_dir():
        reg_fn = getattr(migrations_mod, "register_fleet_repo", None)
        if callable(reg_fn):
            try:
                reg_fn(repo_dir, auto=True)
            except Exception:
                pass

    prefix = "[dry-run] " if args.dry_run else ""
    actions: list[str] = []
    if plugin_report.get("changed"):
        actions.append(f"{prefix}plugin: {plugin_report['reason']}")
    actions.extend(mig_report.get("actions") or [])

    warnings: list[str] = []
    if plugin_report.get("status") == "error":
        warnings.append(f"plugin refresh failed: {plugin_report['reason']}")
    if lockfile_error is not None:
        warnings.append(f"lockfile update failed (rolled back config): {lockfile_error}")
    warnings.extend(mig_report.get("warnings") or [])

    legacy_filtered = _filter_legacy_plugins(list(mig_report.get("legacy_plugins") or []))
    modified_files = _collect_modified_files(mig_report, lockfile_written=lockfile_written)
    if lockfile_written:
        actions.append(f"{prefix}lockfile: updated .ops/fractalpus.lock.json")

    config_payload = dict(mig_report.get("config") or {})
    config_payload["lockfile_written"] = lockfile_written
    config_payload["modified_files"] = modified_files

    payload: dict[str, Any] = {
        "repo_dir": mig_report.get("repo_dir", str(repo_dir)),
        "dry_run": bool(args.dry_run),
        "changed": bool(plugin_report.get("changed") or mig_report.get("changed") or lockfile_written),
        "plugin_refresh": plugin_report,
        "config": config_payload,
        "agents_md": mig_report.get("agents_md", {}),
        "legacy_plugins": legacy_filtered,
        "migration_note": MIGRATION_NOTE_V1_2,
        "actions": actions,
        "warnings": warnings,
    }
    if lockfile_error is not None:
        payload["error"] = f"lockfile update failed: {lockfile_error}"

    has_error = (
        plugin_report.get("status") == "error"
        or lockfile_error is not None
        or _migration_report_has_error(mig_report)
    )

    if args.json:
        print(json.dumps(payload, indent=2))
        return 1 if has_error else 0

    mode_label = "Fractalpus Upgrade (dry-run):" if args.dry_run else "Fractalpus Upgrade:"
    print(mode_label)
    print(f"  plugin        : [{plugin_report['status']}] {plugin_report['reason']}")
    cfg = payload["config"]
    print(
        f"  config        : [{cfg.get('status', 'unknown')}] {cfg.get('config_path', '')}"
        + (f" ({len(cfg.get('changes', []))} change(s))" if cfg.get("changes") else "")
    )
    agents = payload["agents_md"]
    print(f"  AGENTS.md     : [{agents.get('status', 'unknown')}] {agents.get('reason', '')}")
    if actions:
        print("Actions:")
        for act in actions:
            print(f"  - {act}")
    legacy = payload["legacy_plugins"]
    if legacy:
        print(f"Legacy / Conflicting Plugins ({len(legacy)}):")
        for item in legacy:
            print(f"  - {item.get('name')} ({item.get('kind', 'unknown')}) at {item.get('path')}: {item.get('reason')}")
            for step in item.get("cutover_steps") or []:
                print(f"      * {step}")
    if warnings:
        print("Warnings:")
        for w in warnings:
            print(f"  ! {w}")
    print(f"Modified files to commit: {', '.join(modified_files) if modified_files else '(none)'}")
    print(f"  {MIGRATION_NOTE_V1_2}")
    print("Result:", "ERROR" if has_error else ("CHANGES PLANNED" if (args.dry_run and payload["changed"]) else "OK"))
    return 1 if has_error else 0


def cmd_fleet_list(args: argparse.Namespace) -> int:
    migrations_mod = _try_load_migrations_module()
    if migrations_mod is None or not callable(getattr(migrations_mod, "list_fleet_repos", None)):
        msg = "scripts/migrations.py fleet helpers are unavailable"
        if args.json:
            print(json.dumps({"error": msg}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    try:
        data = migrations_mod.list_fleet_repos()
    except ValueError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    repos = data.get("repos") or []
    active_repos = [r for r in repos if r.get("exists")]
    stale_repos = [r for r in repos if not r.get("exists")]
    if args.json:
        payload = dict(data)
        payload["active_count"] = len(active_repos)
        payload["missing_count"] = len(stale_repos)
        print(json.dumps(payload, indent=2))
        return 0
    if not repos:
        print(f"Fleet Registry ({data['registry_path']}): 0 repo(s)")
        print("  (no repositories registered)")
        return 0
    print(
        f"Fleet Registry ({data['registry_path']}): "
        f"{len(active_repos)} active, {len(stale_repos)} missing ({len(repos)} total)"
    )
    for item in active_repos:
        print(f"  - {item.get('name', '')}  {item.get('path', '')}  [ok]")
    if stale_repos:
        print(f"Missing / Stale ({len(stale_repos)}):")
        show_all = bool(getattr(args, "all", False))
        shown_stale = stale_repos if show_all else stale_repos[:5]
        for item in shown_stale:
            print(f"  - {item.get('name', '')}  {item.get('path', '')}  [missing]")
        if not show_all and len(stale_repos) > 5:
            print(f"  ... and {len(stale_repos) - 5} more missing (use --all to show all)")
        print("  Hint: prune stale entries with 'fractalpus fleet remove <name|path>'")
    return 0


def cmd_fleet_add(args: argparse.Namespace) -> int:
    migrations_mod = _try_load_migrations_module()
    if migrations_mod is None or not callable(getattr(migrations_mod, "register_fleet_repo", None)):
        msg = "scripts/migrations.py fleet helpers are unavailable"
        if args.json:
            print(json.dumps({"error": msg}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    repo_path = Path(args.repo_dir).expanduser().resolve()
    if not repo_path.is_dir():
        msg = f"directory does not exist: {repo_path}"
        if args.json:
            print(json.dumps({"error": msg, "path": str(repo_path)}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    try:
        result = migrations_mod.register_fleet_repo(repo_path, name=args.name)
    except ValueError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    entry = result.get("entry") or {}
    print(f"{result.get('action', 'updated')}: {entry.get('name', '')} ({entry.get('path', '')}) -> {result.get('registry_path', '')}")
    return 0


def cmd_fleet_remove(args: argparse.Namespace) -> int:
    migrations_mod = _try_load_migrations_module()
    if migrations_mod is None or not callable(getattr(migrations_mod, "remove_fleet_repo", None)):
        msg = "scripts/migrations.py fleet helpers are unavailable"
        if args.json:
            print(json.dumps({"error": msg}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    try:
        result = migrations_mod.remove_fleet_repo(args.target)
    except ValueError as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1
    if not result.get("removed"):
        msg = f"repository not found in fleet registry: {args.target}"
        if args.json:
            print(json.dumps({**result, "error": msg}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    for entry in result.get("removed_entries") or []:
        print(f"removed: {entry.get('name', '')} ({entry.get('path', '')})")
    return 0


def cmd_models_show(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    cfg_path = Path(args.config).expanduser().resolve() if args.config else None
    cfg = _load_effective_config(repo_dir=repo_dir, config_path=cfg_path)
    plugin_root = find_plugin_root()
    config_loader_mod = _load_script_module("config_loader", plugin_root=plugin_root)
    resolve_gear_models_fn = (
        getattr(config_loader_mod, "resolve_active_gear_models", None)
        if config_loader_mod is not None
        else None
    )
    explicit_models = _get_models_dict(cfg)
    if callable(resolve_gear_models_fn):
        gear_info = resolve_gear_models_fn(repo_dir, cfg=cfg, plugin_root=plugin_root)
        gear_models = gear_info.get("models") if isinstance(gear_info, dict) else None
        if isinstance(gear_models, dict):
            base_models = _get_models_dict(_load_base_config(plugin_root))
            merged = dict(gear_models)
            if explicit_models != base_models:
                merged.update(
                    {k: v for k, v in explicit_models.items() if isinstance(v, str) and v.strip()}
                )
            models = _with_l3_model_defaults(merged)
        else:
            models = _with_l3_model_defaults(explicit_models)
    else:
        models = _with_l3_model_defaults(explicit_models)
    role_overrides = _get_resolved_role_overrides(cfg)
    banned = _get_banned_list(cfg)
    if args.json:
        print(
            json.dumps(
                {
                    "models": models,
                    "role_overrides": role_overrides,
                    "banned_models": cfg.get("banned_models", {}),
                },
                indent=2,
            )
        )
        return 0
    print("Effective Fractalpus model tiers:")
    for tier, model in models.items():
        print(f"  {tier:18s}: {model}")
    print(f"  {'banned':18s}: {', '.join(banned) if banned else '(none)'}")
    if role_overrides:
        print("Role overrides:")
        for role, model in role_overrides.items():
            print(f"  {role:18s}-> {model}")
    else:
        print("Role overrides: (none)")
    return 0


def _build_ban_check_config(
    plugin_root: Path,
    target_cfg: dict[str, Any],
    *,
    target_path: Path | None = None,
    include_effective: bool = True,
) -> dict[str, Any]:
    """Union plugin, user, optional effective, target, and env banned-model lists."""
    ban_sources: list[Any] = [
        _load_base_config(plugin_root).get("banned_models"),
    ]
    user_cfg_env = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    user_cfg_path = (
        Path(user_cfg_env).expanduser()
        if user_cfg_env
        else (Path.home() / ".config" / "fractalpus" / "config.json")
    )
    if user_cfg_path.is_file():
        try:
            ban_sources.append(_read_json(user_cfg_path).get("banned_models"))
        except Exception:
            pass
    if include_effective and target_path is not None:
        inferred_repo = target_path.parent.parent if target_path.parent.name == ".ops" else target_path.parent
        eff_cfg = _load_effective_config(
            repo_dir=inferred_repo,
            config_path=target_path if target_path.is_file() else None,
        )
        ban_sources.append(eff_cfg.get("banned_models"))
    ban_sources.append(target_cfg.get("banned_models"))
    env_bans = _get_env_banned_substrings()
    if env_bans:
        ban_sources.append({"universal_substrings": env_bans})
    return {"banned_models": _merge_banned_models(*ban_sources)}


def cmd_models_set(args: argparse.Namespace) -> int:
    target = _resolve_writable_or_error(config_arg=args.config, repo_arg=args.repo)
    if target is None:
        return 2
    plugin_root = find_plugin_root()
    if target.is_file():
        cfg = _read_json(target)
    else:
        cfg = _load_base_config(plugin_root)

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
    config_loader_mod = _load_script_module("config_loader", plugin_root=plugin_root)
    is_model_banned_fn = getattr(config_loader_mod, "is_model_banned", None) if config_loader_mod is not None else None

    for cli_attr, cfg_key in _MODEL_KEY_MAP.items():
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
                hit = _find_banned_substring(cleaned, ban_check_cfg, allow_l0=allow_l0)
                if hit is not None:
                    print(
                        f"error: model {cleaned!r} for tier '{cfg_key}' matches banned substring {hit!r}",
                        file=sys.stderr,
                    )
                    return 1
            models[cfg_key] = cleaned
            changed = True
    cfg[models_key] = models

    if not changed:
        print(
            "error: specify at least one tier flag (--l0/--l1/--l2/--l3/--l3-subagent/--worker/--subagent/--peer-sniper) or --ban/--clear-bans",
            file=sys.stderr,
        )
        return 2

    _atomic_write_json(target, cfg)
    print(f"updated {target}")
    for tier, model in cfg[models_key].items():
        if isinstance(model, str):
            print(f"  {tier:18s}: {model}")
    banned = _get_banned_list(cfg)
    print(f"  {'banned':18s}: {', '.join(banned) if banned else '(none)'}")
    return 0


def cmd_preset(args: argparse.Namespace) -> int:
    plugin_root = find_plugin_root()
    if args.list or not args.name:
        presets = _list_presets(plugin_root)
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

    preset_path = _resolve_preset_path(plugin_root, args.name)
    target = _resolve_writable_or_error(config_arg=args.config, repo_arg=args.repo)
    if target is None:
        return 2
    preset_data = _read_json(preset_path)
    base = _read_json(target) if target.is_file() else _load_base_config(plugin_root)
    merged = _deep_merge(base, preset_data)
    preset_label = preset_path.stem
    merged["preset"] = preset_label[len("preset-") :] if preset_label.startswith("preset-") else preset_label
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
    for tier, model in _get_models_dict(merged).items():
        if tier in _MODEL_KEY_MAP or tier in ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper"):
            allow_l0 = tier in ("l0", "peer_sniper")
            hit = _find_banned_substring(model, ban_check_cfg, allow_l0=allow_l0)
            if hit is not None:
                print(
                    f"error: preset {preset_path.name} sets model {model!r} for tier '{tier}' matching banned substring {hit!r}",
                    file=sys.stderr,
                )
                return 1
    _atomic_write_json(target, merged)
    print(f"applied preset {preset_path.name} -> {target}")
    models = _get_models_dict(merged)
    for tier, model in models.items():
        print(f"  {tier:12s}: {model}")
    return 0


def _import_gear_shifting() -> Any:
    """Import ``scripts/gear_shifting.py`` via sibling loader without mutating ``sys.path``."""
    mod = _load_script_module("gear_shifting")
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
    gs = _import_gear_shifting()
    target = _resolve_target_config_path(
        config_arg=args.config,
        repo_arg=args.repo,
        create_if_missing=False,
    )
    cfg = _load_effective_config(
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
    resolved = gs.resolve_gear(cfg, slot=slot, epic=epic, path=path)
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
    gs = _import_gear_shifting()
    plugin_root = find_plugin_root()
    target = _resolve_writable_or_error(
        config_arg=args.config,
        repo_arg=args.repo,
        emit_json=bool(getattr(args, "json", False)),
    )
    if target is None:
        return 2
    cfg = _read_json(target) if target.is_file() else _load_base_config(plugin_root)
    effective_cfg = _load_effective_config(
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
                print(f"error: {exc}", file=sys.stderr)
                return 2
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
        print(f"error: {exc}", file=sys.stderr)
        return 2
    _atomic_write_json(target, cfg)
    if args.json:
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0
    print(
        f"set gear {receipt['to_gear']} for scope={receipt['scope']} "
        f"(from={receipt['from_gear']}, envelope=[{receipt['min_gear']}, {receipt['max_gear']}], "
        f"override={receipt['override']}, clamped={receipt['clamped']}) -> {target}"
    )
    return 0


def _run_tool_version(cmd: list[str]) -> tuple[bool, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
        if proc.returncode == 0:
            line = (proc.stdout or proc.stderr).strip().splitlines()[0]
            return True, line
        return False, f"exit {proc.returncode}"
    except FileNotFoundError:
        return False, "not found in PATH"
    except Exception as exc:
        return False, str(exc)


def _run_doctor_checks(repo_dir: Path, plugins_dir: Path) -> dict[str, Any]:
    """Run all Fractalpus health checks and return `{"ok": bool, "checks": list}`."""
    plugin_root = find_plugin_root()
    checks: list[dict[str, str]] = []

    def add_check(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    # 1. Plugin config
    plugin_cfg_path = plugin_root / "fractalpus.config.json"
    if plugin_cfg_path.is_file():
        try:
            cfg = _read_json(plugin_cfg_path)
            models = _get_models_dict(cfg)
            missing = [k for k in ("l0", "l1", "l2", "worker") if not models.get(k)]
            if missing:
                add_check("plugin_config", "FAIL", f"missing model tiers: {', '.join(missing)}")
            else:
                add_check("plugin_config", "PASS", f"valid ({plugin_cfg_path})")
        except Exception as exc:
            add_check("plugin_config", "FAIL", f"invalid JSON: {exc}")
    else:
        add_check("plugin_config", "WARN", f"not found at {plugin_cfg_path}")

    # 2. Repo config (if present)
    repo_cfg_path = None
    for rel in (".ops/fractalpus.json", ".ops/ORG_CONFIG.json"):
        cand = repo_dir / rel
        if cand.is_file():
            repo_cfg_path = cand
            break
    if repo_cfg_path:
        try:
            rcfg = _read_json(repo_cfg_path)
            _get_models_dict(rcfg)
            cfg_loader = _load_script_module("config_loader", plugin_root=plugin_root)
            validate_fn = getattr(cfg_loader, "validate_shift_budgets_by_level", None) if cfg_loader is not None else None
            sb_errors = validate_fn(rcfg.get("shift_budgets")) if callable(validate_fn) else []
            if sb_errors:
                add_check("repo_config", "FAIL", f"invalid shift_budgets in {repo_cfg_path}: {'; '.join(sb_errors)}")
            else:
                add_check("repo_config", "PASS", f"valid ({repo_cfg_path})")
        except Exception as exc:
            add_check("repo_config", "FAIL", f"invalid JSON in {repo_cfg_path}: {exc}")
    else:
        add_check("repo_config", "WARN", f"no .ops/fractalpus.json in {repo_dir}")

    # 2b. Machine-local override config (only check when present)
    local_cfg_path = repo_dir / ".ops" / "fractalpus.local.json"
    if local_cfg_path.is_file():
        try:
            _read_json(local_cfg_path)
            add_check("local_config", "PASS", f"valid ({local_cfg_path})")
        except Exception as exc:
            add_check("local_config", "FAIL", f"invalid JSON in {local_cfg_path}: {exc}")

    # 2b2. Config <-> lockfile sync check
    sync_cfg_path = repo_dir / ".ops" / "fractalpus.json"
    sync_lock_path = repo_dir / ".ops" / "fractalpus.lock.json"
    has_sync_cfg = sync_cfg_path.is_file()
    has_sync_lock = sync_lock_path.is_file()
    if has_sync_cfg and has_sync_lock:
        try:
            sync_cfg = _read_json(sync_cfg_path)
            sync_lock = _read_json(sync_lock_path)
        except Exception as exc:
            add_check("config_lock_sync", "FAIL", f"invalid JSON in config or lockfile: {exc}")
        else:
            cfg_sv = str(sync_cfg.get("schema_version") or "").strip()
            lock_sv = str(sync_lock.get("schema_version") or "").strip()
            lock_ver = str(sync_lock.get("installed_version") or "").strip()
            plugin_ver = get_plugin_version(plugin_root)
            if cfg_sv and lock_sv and cfg_sv != lock_sv:
                add_check(
                    "config_lock_sync",
                    "FAIL",
                    f"schema_version mismatch: fractalpus.json={cfg_sv} vs fractalpus.lock.json={lock_sv}",
                )
            elif lock_ver and plugin_ver and lock_ver != plugin_ver:
                add_check(
                    "config_lock_sync",
                    "WARN",
                    (
                        f"version drift: lockfile {sync_lock_path} installed_version={lock_ver} vs plugin={plugin_ver}; "
                        f"run 'fractalpus upgrade --repo \"{repo_dir}\"' to sync"
                    ),
                )
            else:
                add_check(
                    "config_lock_sync",
                    "PASS",
                    f"config and lockfile synced (schema={cfg_sv or 'unset'}, version={lock_ver or plugin_ver})",
                )
    elif has_sync_cfg != has_sync_lock:
        present_path = sync_cfg_path if has_sync_cfg else sync_lock_path
        missing_path = sync_lock_path if has_sync_cfg else sync_cfg_path
        add_check(
            "config_lock_sync",
            "WARN",
            f"only {present_path} exists ({missing_path} missing); run 'fractalpus upgrade --repo \"{repo_dir}\"' to sync",
        )

    # 2c. Duplicate / legacy / corrupt plugin detection (WARN only during cutover)
    migrations_mod = _try_load_migrations_module()
    if migrations_mod is not None and callable(getattr(migrations_mod, "detect_legacy_plugins", None)):
        plugin_conflicts = _filter_legacy_plugins(
            list(migrations_mod.detect_legacy_plugins(plugins_dir=plugins_dir) or [])
        )
    else:
        plugin_conflicts = _detect_legacy_plugins(plugins_dir)
    corrupt_plugins = _detect_corrupt_plugins(plugins_dir)
    seen_conflict_keys = {
        (str(item.get("path") or ""), str(item.get("manifest_path") or ""))
        for item in plugin_conflicts
        if isinstance(item, dict)
    }
    for citem in corrupt_plugins:
        key = (str(citem.get("path") or ""), str(citem.get("manifest_path") or ""))
        if key not in seen_conflict_keys:
            plugin_conflicts.append(citem)
            seen_conflict_keys.add(key)
    if plugin_conflicts:
        parts: list[str] = []
        for item in plugin_conflicts:
            if item.get("corrupt") and item.get("manifest_path"):
                parts.append(f"{item.get('name')} ({item.get('manifest_path')}: {item.get('reason')})")
            else:
                parts.append(f"{item.get('name')} ({item.get('path')})")
        listed = ", ".join(parts)
        add_check(
            "plugin_conflicts",
            "WARN",
            f"conflicting/legacy/corrupt plugin(s) detected: {listed}; "
            "run 'fractalpus upgrade --migrate-legacy' or follow manual cutover steps",
        )
    else:
        add_check("plugin_conflicts", "PASS", "no conflicting/legacy plugins detected")

    # 3. git
    ok_git, git_info = _run_tool_version(["git", "--version"])
    add_check("git", "PASS" if ok_git else "FAIL", git_info)

    # 3b. Unborn HEAD preflight (F-8)
    is_unborn, head_detail = _check_unborn_head(repo_dir)
    if is_unborn:
        add_check(
            "git_head",
            "WARN",
            "unborn HEAD (0 commits); run 'git commit --allow-empty -m \"chore: initial baseline\"' or 'fractalpus init --bootstrap-main'",
        )
    elif head_detail == "HEAD commit present":
        add_check("git_head", "PASS", head_detail)

    # 3c. Compact capability / version-skew check (F-7)
    try:
        caps = _collect_capabilities(repo_dir, plugin_root)
        if caps.get("stale_checkout_detected"):
            add_check("capabilities_skew", "WARN", str(caps.get("stale_checkout_detail") or "version skew detected"))
        else:
            iv = caps.get("installed_version") or {}
            add_check(
                "capabilities_skew",
                "PASS",
                f"plugin={iv.get('plugin') or 'unknown'} wheel={iv.get('wheel') or 'uninstalled'}",
            )
    except Exception as exc:
        add_check("capabilities_skew", "WARN", f"capability probe failed: {exc}")

    # 4. gh CLI
    ok_gh, gh_info = _run_tool_version(["gh", "--version"])
    add_check("gh", "PASS" if ok_gh else "WARN", gh_info)

    # 5. Hooks manifest & scripts
    hooks_json = plugin_root / "hooks.json"
    hooks_raw_text = ""
    if hooks_json.is_file():
        try:
            _read_json(hooks_json)
            hooks_raw_text = hooks_json.read_text(encoding="utf-8")
            add_check("hooks_json", "PASS", f"valid ({hooks_json})")
        except Exception as exc:
            add_check("hooks_json", "FAIL", f"invalid JSON: {exc}")
    else:
        add_check("hooks_json", "WARN", f"not found at {hooks_json}")

    # 5b. Topology config (including optional Wave 6 L3 budgets & L2 enforcement mode)
    eff_cfg_for_checks: dict[str, Any] | None = None
    try:
        eff_cfg = _load_effective_config(repo_dir=repo_dir)
        eff_cfg_for_checks = eff_cfg
        cfg_loader_eff = _load_script_module("config_loader", plugin_root=plugin_root)
        validate_eff_fn = getattr(cfg_loader_eff, "validate_effective_config", None) if cfg_loader_eff is not None else None
        if callable(validate_eff_fn) and isinstance(eff_cfg_for_checks, dict):
            raw_res = validate_eff_fn(eff_cfg_for_checks)
            if isinstance(raw_res, dict):
                is_ok = bool(raw_res.get("ok", True))
                errors = list(raw_res.get("errors") or [])
                contradictions = list(raw_res.get("contradictions") or [])
                warnings = list(raw_res.get("warnings") or [])
                provenance_issues = list(raw_res.get("provenance_issues") or [])
                issues: list[str] = [str(e) for e in errors]
                remediation_cmds: list[str] = []
                for c in contradictions:
                    if isinstance(c, dict):
                        c_path = str(c.get("path") or "")
                        issues.append(f"{c_path}: {c.get('model')} ({c.get('reason')})")
                        m_tier = re.search(r"\bmodels\.([a-z0-9_]+)\b", c_path)
                        if m_tier:
                            cmd_hint = f"fractalpus models set --{m_tier.group(1)} <allowed_model>"
                            if cmd_hint not in remediation_cmds:
                                remediation_cmds.append(cmd_hint)
                    else:
                        c_str = str(c)
                        issues.append(c_str)
                        m_tier = re.search(r"\bmodels\.([a-z0-9_]+)\b", c_str)
                        if m_tier:
                            cmd_hint = f"fractalpus models set --{m_tier.group(1)} <allowed_model>"
                            if cmd_hint not in remediation_cmds:
                                remediation_cmds.append(cmd_hint)
                for e in errors:
                    m_tier = re.search(r"\bmodels\.([a-z0-9_]+)\b", str(e))
                    if m_tier:
                        cmd_hint = f"fractalpus models set --{m_tier.group(1)} <allowed_model>"
                        if cmd_hint not in remediation_cmds:
                            remediation_cmds.append(cmd_hint)
                if not is_ok or issues:
                    remed_suffix = (
                        f" (remediate: {'; '.join(remediation_cmds)})"
                        if remediation_cmds
                        else ""
                    )
                    add_check(
                        "config_contradictions",
                        "FAIL",
                        f"{len(issues)} config contradiction(s): {'; '.join(issues[:5])}{remed_suffix}",
                    )
                elif warnings or provenance_issues:
                    warn_items = [str(w) for w in (warnings + provenance_issues)]
                    add_check(
                        "config_contradictions",
                        "WARN",
                        f"{len(warn_items)} config warning(s): {'; '.join(warn_items[:5])}",
                    )
                else:
                    add_check("config_contradictions", "PASS", "no tier/role/gear vs banned_models contradictions")
            else:
                cfg_contradictions = list(raw_res or [])
                if cfg_contradictions:
                    remediation_cmds = []
                    for x in cfg_contradictions:
                        m_tier = re.search(r"\bmodels\.([a-z0-9_]+)\b", str(x))
                        if m_tier:
                            cmd_hint = f"fractalpus models set --{m_tier.group(1)} <allowed_model>"
                            if cmd_hint not in remediation_cmds:
                                remediation_cmds.append(cmd_hint)
                    remed_suffix = (
                        f" (remediate: {'; '.join(remediation_cmds)})"
                        if remediation_cmds
                        else ""
                    )
                    add_check(
                        "config_contradictions",
                        "FAIL",
                        f"{len(cfg_contradictions)} config contradiction(s): {'; '.join(str(x) for x in cfg_contradictions[:5])}{remed_suffix}",
                    )
                else:
                    add_check("config_contradictions", "PASS", "no tier/role/gear vs banned_models contradictions")
        topo = eff_cfg.get("topology")
        topo_errors: list[str] = []
        l3_topo_summary: list[str] = []
        if not isinstance(topo, dict):
            topo_errors.append("missing or non-object 'topology'")
        else:
            if not isinstance(topo.get("fanout_law"), dict):
                topo_errors.append("fanout_law must be an object")
            if not isinstance(topo.get("enforce_topology_hook"), bool):
                topo_errors.append("enforce_topology_hook must be a boolean")
            if not isinstance(topo.get("forbid_direct_code_edits_at"), list):
                topo_errors.append("forbid_direct_code_edits_at must be a list")
            if not isinstance(topo.get("allowed_coordinator_edit_globs"), list):
                topo_errors.append("allowed_coordinator_edit_globs must be a list")
            for k in ("max_parallel_l1", "max_parallel_l2_per_l1", "max_workers_per_l2"):
                v = topo.get(k)
                if not (v is None or (isinstance(v, int) and not isinstance(v, bool) and v >= 0)):
                    topo_errors.append(f"{k} must be null, 0 (unlimited), or a positive integer")
            for k in ("max_parallel_l3_per_l2", "max_subagents_per_l3", "l2_direct_edit_soft_limit"):
                if k in topo:
                    v = topo[k]
                    if k == "l2_direct_edit_soft_limit":
                        if not (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
                            topo_errors.append(f"{k} must be a non-negative integer (>= 0)")
                        else:
                            l3_topo_summary.append(f"{k}={v}")
                    else:
                        if not (v is None or (isinstance(v, int) and not isinstance(v, bool) and v >= 0)):
                            topo_errors.append(f"{k} must be null, 0 (unlimited), or a positive integer")
                        else:
                            l3_topo_summary.append(f"{k}={'unlimited' if not v else v}")
                else:
                    l3_topo_summary.append(f"{k}=unset")
            if "l2_enforce_mode" in topo:
                mode_val = topo["l2_enforce_mode"]
                if not (isinstance(mode_val, str) and mode_val.strip().lower() in _VALID_L2_ENFORCE_MODES):
                    topo_errors.append(
                        f"l2_enforce_mode must be one of {'|'.join(_VALID_L2_ENFORCE_MODES)}"
                    )
                else:
                    l3_topo_summary.append(f"l2_enforce_mode={mode_val.strip().lower()}")
            else:
                l3_topo_summary.append("l2_enforce_mode=unset")
        if topo_errors:
            add_check("topology_config", "FAIL", "; ".join(topo_errors))
        else:
            add_check(
                "topology_config",
                "PASS",
                f"effective topology config valid ({', '.join(l3_topo_summary)})",
            )
    except Exception as exc:
        add_check("topology_config", "FAIL", f"error loading topology config: {exc}")

    # 5b2. L3 models & readiness (safe fallback on pre-6A configs; fail if explicitly invalid or banned)
    try:
        if eff_cfg_for_checks is None:
            eff_cfg_for_checks = _load_effective_config(repo_dir=repo_dir)
        raw_models = eff_cfg_for_checks.get("models")
        l3_errors: list[str] = []
        l3_summary: list[str] = []
        if not isinstance(raw_models, dict):
            l3_errors.append("missing or non-object 'models'")
        else:
            str_models = _get_models_dict(eff_cfg_for_checks)
            fallback_map = _with_l3_model_defaults(str_models)
            for tier in ("l3", "l3_subagent"):
                if tier in raw_models:
                    val = raw_models[tier]
                    if not isinstance(val, str) or not val.strip():
                        l3_errors.append(f"models.{tier} must be a non-empty string")
                    else:
                        cleaned = val.strip()
                        hit = _find_banned_substring(cleaned, eff_cfg_for_checks, allow_l0=False)
                        if hit is not None:
                            l3_errors.append(
                                f"models.{tier}={cleaned!r} matches banned substring {hit!r} "
                                f"(remediate: fractalpus models set --{tier} <allowed_model>)"
                            )
                        else:
                            l3_summary.append(f"{tier}={cleaned}")
                else:
                    fb = fallback_map.get(tier, "")
                    l3_summary.append(f"{tier}={fb} (fallback)" if fb else f"{tier}=unset")
        if l3_errors:
            add_check("l3_models", "FAIL", "; ".join(l3_errors))
        else:
            add_check("l3_models", "PASS", f"effective L3 models valid ({', '.join(l3_summary)})")
    except Exception as exc:
        add_check("l3_models", "FAIL", f"error validating L3 models: {exc}")

    # 5c. Topology guard hook
    guard_hook = plugin_root / "hooks" / "fractal_topology_guard.py"
    if guard_hook.is_file() and "fractal_topology_guard.py" in hooks_raw_text:
        add_check("topology_guard_hook", "PASS", f"present and wired ({guard_hook})")
    elif not guard_hook.is_file():
        add_check("topology_guard_hook", "WARN", f"missing ({guard_hook})")
    else:
        add_check("topology_guard_hook", "WARN", "present but not wired in hooks.json")

    # 6. Core runtime scripts
    scripts_dir = plugin_root / "scripts"
    expected_scripts = ("config_loader.py", "org_bus.py", "pcp_engine.py", "gh_board.py")
    missing_scripts = [s for s in expected_scripts if not (scripts_dir / s).is_file()]
    if missing_scripts:
        add_check("core_scripts", "WARN", f"missing: {', '.join(missing_scripts)}")
    else:
        add_check("core_scripts", "PASS", "all core scripts present")

    # 6b. GitHub Issues board pillar (config + gh_board.py)
    gh_script = scripts_dir / "gh_board.py"
    try:
        eff_gh_cfg = _load_effective_config(repo_dir=repo_dir)
        gh_obj = eff_gh_cfg.get("github")
        gh_errors: list[str] = []
        if not isinstance(gh_obj, dict):
            gh_errors.append("missing or non-object 'github'")
        else:
            if not isinstance(gh_obj.get("repo", ""), str):
                gh_errors.append("github.repo must be a string")
            if not isinstance(gh_obj.get("enforce_issue_binding", True), bool):
                gh_errors.append("github.enforce_issue_binding must be a boolean")
            if not isinstance(gh_obj.get("require_sub_issues_per_wave", True), bool):
                gh_errors.append("github.require_sub_issues_per_wave must be a boolean")
            if not isinstance(gh_obj.get("labels", {}), dict):
                gh_errors.append("github.labels must be an object")
            if not isinstance(gh_obj.get("peer_swarms", []), list):
                gh_errors.append("github.peer_swarms must be a list")
        if gh_errors:
            add_check("github_board", "FAIL", "; ".join(gh_errors))
        elif not gh_script.is_file():
            add_check("github_board", "WARN", f"missing ({gh_script})")
        else:
            gh_repo = str((gh_obj or {}).get("repo") or "").strip()
            enforce_txt = "enforced" if (gh_obj or {}).get("enforce_issue_binding", True) else "optional"
            repo_txt = f"repo={gh_repo}" if gh_repo else "repo=unconfigured"
            status_val = "PASS" if (ok_gh or not gh_repo) else "WARN"
            note = "" if (ok_gh or not gh_repo) else " (gh CLI unavailable)"
            add_check("github_board", status_val, f"gh_board.py ready ({repo_txt}, binding={enforce_txt}){note}")
    except Exception as exc:
        add_check("github_board", "FAIL", f"error loading github config: {exc}")

    # 7. Repo .ops state
    for rel in (".ops/MISSION.json", ".ops/CURRENT.md"):
        p = repo_dir / rel
        if p.is_file():
            add_check(rel, "PASS", f"present ({p})")
        else:
            add_check(rel, "WARN", f"missing ({p})")

    # 8. Detected repo toolchains (advisory PASS/WARN — never FAIL)
    repo_profile_for_doctor: dict[str, Any] | None = None
    if eff_cfg_for_checks is not None and isinstance(eff_cfg_for_checks.get("repo_profile"), dict):
        repo_profile_for_doctor = eff_cfg_for_checks["repo_profile"]
    else:
        profiler_mod = _try_load_profiler_module()
        if profiler_mod is not None and callable(getattr(profiler_mod, "profile_repo", None)):
            try:
                repo_profile_for_doctor = profiler_mod.profile_repo(repo_dir)
            except Exception:
                repo_profile_for_doctor = None

    _LANG_TO_EXEC: dict[str, str] = {
        "rust": "rustc",
        "python": "python",
        "typescript": "node",
        "javascript": "node",
        "go": "go",
        "java": "java",
        "csharp": "dotnet",
        "c#": "dotnet",
        "ruby": "ruby",
        "php": "php",
        "kotlin": "java",
        "elixir": "elixir",
        "zig": "zig",
    }

    raw_cmds: list[str] = []
    detected_bins_set: set[str] = set()
    if isinstance(repo_profile_for_doctor, dict):
        prof_cmds = repo_profile_for_doctor.get("commands")
        if isinstance(prof_cmds, dict):
            for key in ("test", "lint", "typecheck", "build"):
                vals = prof_cmds.get(key)
                if isinstance(vals, list):
                    raw_cmds.extend(str(v).strip() for v in vals if str(v).strip())
        prof_langs = repo_profile_for_doctor.get("languages")
        if isinstance(prof_langs, list):
            for lang in prof_langs:
                if isinstance(lang, str):
                    mapped = _LANG_TO_EXEC.get(lang.strip().lower())
                    if mapped:
                        detected_bins_set.add(mapped)
        pkgs = repo_profile_for_doctor.get("packages")
        if isinstance(pkgs, list):
            for pkg in pkgs:
                if not isinstance(pkg, dict):
                    continue
                pkg_lang = pkg.get("language")
                if isinstance(pkg_lang, str):
                    mapped = _LANG_TO_EXEC.get(pkg_lang.strip().lower())
                    if mapped:
                        detected_bins_set.add(mapped)
                pkg_cmds = pkg.get("commands")
                if isinstance(pkg_cmds, dict):
                    for key in ("test", "lint", "typecheck", "build"):
                        vals = pkg_cmds.get(key)
                        if isinstance(vals, str) and vals.strip():
                            raw_cmds.append(vals.strip())
                        elif isinstance(vals, list):
                            raw_cmds.extend(str(v).strip() for v in vals if isinstance(v, str) and v.strip())
                elif isinstance(pkg_cmds, list):
                    raw_cmds.extend(str(v).strip() for v in pkg_cmds if isinstance(v, str) and v.strip())

    for cmd_str in raw_cmds:
        s = cmd_str.strip()
        if not s or s.startswith("(") or s.startswith("cd "):
            continue
        parts = s.split()
        if not parts:
            continue
        head = parts[0]
        if ("/" in head or "\\" in head) and not (head.startswith("./") or head.startswith(".\\")):
            continue
        if head in ("uv", "poetry") and len(parts) >= 2 and parts[1] == "run":
            detected_bins_set.add(head)
        else:
            detected_bins_set.add(head)

    detected_bins = sorted(detected_bins_set)
    found_bins: list[str] = []
    missing_bins: list[str] = []
    for bin_name in detected_bins:
        if bin_name.startswith("./") or bin_name.startswith(".\\"):
            if (repo_dir / bin_name).is_file():
                found_bins.append(bin_name)
            else:
                missing_bins.append(bin_name)
        elif "/" in bin_name or "\\" in bin_name:
            continue
        elif shutil.which(bin_name) is not None:
            found_bins.append(bin_name)
        else:
            missing_bins.append(bin_name)

    repo_toolchains_summary: dict[str, list[str]] = {
        "detected": detected_bins,
        "found": found_bins,
        "missing": missing_bins,
    }
    if not detected_bins:
        add_check("repo_toolchains", "PASS", "no repo toolchain commands detected")
    elif not missing_bins:
        add_check("repo_toolchains", "PASS", f"all detected toolchains available ({', '.join(found_bins)})")
    else:
        add_check(
            "repo_toolchains",
            "WARN",
            f"missing optional toolchain(s): {', '.join(missing_bins)} (found: {', '.join(found_bins) or 'none'})",
        )

    # 9. Optional accelerators: JEV & Astra (advisory PASS/WARN — never FAIL, never leak secrets)
    jev_status = "degraded_offline_safe"
    jev_detail = "JEV_API_KEY not configured (offline-safe)"
    jev_mod = _load_script_module("jev_adapter", plugin_root=plugin_root)
    jev_key_present = False
    if jev_mod is not None and callable(getattr(jev_mod, "resolve_api_key", None)):
        try:
            _jev_key, jev_src = jev_mod.resolve_api_key()
            jev_key_present = bool(_jev_key)
            if jev_key_present:
                jev_detail = f"configured via {jev_src}"
        except Exception:
            jev_key_present = bool(os.environ.get("JEV_API_KEY", "").strip())
            if jev_key_present:
                jev_detail = "configured via env"
    else:
        jev_key_present = bool(os.environ.get("JEV_API_KEY", "").strip())
        if jev_key_present:
            jev_detail = "configured via env"
    if jev_key_present:
        try:
            from fractalpus.jev_features import extract_topology_features

            if callable(extract_topology_features):
                jev_status = "ready"
            else:
                jev_status = "degraded"
                jev_detail = "fractalpus.jev_features.extract_topology_features is not callable"
        except Exception as exc:  # noqa: BLE001
            jev_status = "degraded"
            jev_detail = f"fractalpus.jev_features import failed: {exc}"

    astra_status = "degraded_offline_safe"
    astra_detail = "codex executable not found (offline-safe)"
    astra_mod = _load_script_module("invoke_astra_portable", plugin_root=plugin_root)
    codex_found = False
    if astra_mod is not None and callable(getattr(astra_mod, "discover_codex_exe", None)):
        try:
            codex_path = astra_mod.discover_codex_exe()
            if codex_path:
                codex_found = True
                astra_detail = "codex executable available"
        except Exception:
            codex_found = False
    else:
        if shutil.which("codex") is not None:
            codex_found = True
            astra_detail = "codex executable available on PATH"
    if codex_found:
        astra_status = "ready"

    accelerators_summary: dict[str, dict[str, str]] = {
        "jev": {"status": jev_status, "detail": jev_detail},
        "astra": {"status": astra_status, "detail": astra_detail},
    }
    accel_check_status = "PASS" if (jev_status == "ready" and astra_status == "ready") else "WARN"
    add_check(
        "accelerators",
        accel_check_status,
        f"jev={jev_status}, astra={astra_status} (optional; offline-safe)",
    )

    # 4. Wheel-vs-plugin version parity & leftover ~-* temp debris check
    debris: list[str] = []
    if plugins_dir.is_dir():
        try:
            debris = sorted(p.name for p in plugins_dir.iterdir() if p.name.startswith("~-"))
        except OSError:
            debris = []

    wheel_ver = ""
    try:
        import fractalpus as _fp

        cand = getattr(_fp, "__version__", None)
        if isinstance(cand, str) and cand.strip():
            wheel_ver = cand.strip()
    except Exception:  # noqa: BLE001
        pass
    if not wheel_ver:
        try:
            import importlib.metadata as _im

            wheel_ver = _im.version("fractalpus").strip()
        except Exception:  # noqa: BLE001
            wheel_ver = ""

    plugin_ver = get_plugin_version(plugin_root)
    pyproject_ver = ""
    pyproject_path = plugin_root / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            m = re.search(
                r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']',
                pyproject_path.read_text(encoding="utf-8-sig"),
            )
            if m:
                pyproject_ver = m.group(1).strip()
        except OSError:
            pyproject_ver = ""

    parity_errors: list[str] = []
    if debris:
        parity_errors.append(f"leftover ~-* temp debris in {plugins_dir}: {', '.join(debris)}")
    if wheel_ver and plugin_ver and wheel_ver != plugin_ver:
        parity_errors.append(f"wheel={wheel_ver} != plugin.json={plugin_ver}")
    if wheel_ver and pyproject_ver and wheel_ver != pyproject_ver:
        parity_errors.append(f"wheel={wheel_ver} != pyproject.toml={pyproject_ver}")

    if parity_errors:
        add_check("wheel_plugin_parity", "FAIL", "; ".join(parity_errors))
    else:
        add_check(
            "wheel_plugin_parity",
            "PASS",
            f"wheel={wheel_ver or 'unknown'}, plugin={plugin_ver or 'unknown'} (no ~-* debris)",
        )

    # Advisory Meta-RSI vitals check (non-blocking; never sets ok=False)
    vitals_mod = None
    try:
        vitals_mod = _load_script_module("org_vitals")
        run_vitals_fn = getattr(vitals_mod, "run_vitals", None) if vitals_mod is not None else None
        if not callable(run_vitals_fn):
            add_check("vitals", "WARN", "advisory: org_vitals module unavailable")
        else:
            v_report = run_vitals_fn(repo_root=repo_dir, fast_local_only=True)
            if not isinstance(v_report, dict):
                add_check("vitals", "WARN", "advisory: org_vitals returned unexpected report type")
            else:
                v_status = str(v_report.get("status", "")).strip().lower()
                v_health = str(v_report.get("health_state", "unknown")).strip() or "unknown"
                v_alarms = v_report.get("alarms")
                alarm_list = v_alarms if isinstance(v_alarms, list) else []
                if v_status == "ok" and not alarm_list and v_health not in {"degraded", "telemetry_unknown"}:
                    add_check("vitals", "PASS", f"health={v_health}, alarms=0 (advisory)")
                else:
                    codes = [
                        str(a.get("code", "")).strip()
                        for a in alarm_list[:3]
                        if isinstance(a, dict) and str(a.get("code", "")).strip()
                    ]
                    suffix = f" ({', '.join(codes)})" if codes else ""
                    add_check(
                        "vitals",
                        "WARN",
                        f"advisory: health={v_health}, alarms={len(alarm_list)}{suffix}",
                    )
    except Exception as exc:  # noqa: BLE001
        add_check("vitals", "WARN", f"advisory: vitals check error ({type(exc).__name__}: {exc})")

    # Advisory stale-registry/orphaned-worktree hygiene check (non-blocking, offline-safe)
    try:
        hygiene_fn = (
            getattr(vitals_mod, "check_registry_worktree_hygiene", None)
            if vitals_mod is not None
            else None
        )
        if not callable(hygiene_fn):
            add_check(
                "registry_worktree_hygiene",
                "WARN",
                "advisory: org_vitals.check_registry_worktree_hygiene unavailable",
            )
        else:
            h_report = hygiene_fn(repo_root=repo_dir, fast_local_only=True)
            if not isinstance(h_report, dict):
                add_check(
                    "registry_worktree_hygiene",
                    "WARN",
                    "advisory: check_registry_worktree_hygiene returned unexpected report type",
                )
            else:
                h_status = str(h_report.get("status", "")).strip().lower()
                stale_cnt = int(h_report.get("stale_registry_count", 0) or 0)
                corrupt_cnt = int(h_report.get("corrupt_registry_count", 0) or 0)
                orphaned_cnt = int(h_report.get("orphaned_worktree_count", 0) or 0)
                h_alarms = h_report.get("alarms")
                h_alarm_list = h_alarms if isinstance(h_alarms, list) else []
                if (
                    h_status == "ok"
                    and stale_cnt == 0
                    and corrupt_cnt == 0
                    and orphaned_cnt == 0
                    and not h_alarm_list
                ):
                    add_check(
                        "registry_worktree_hygiene",
                        "PASS",
                        "stale=0, corrupt=0, orphaned=0 (advisory)",
                    )
                else:
                    add_check(
                        "registry_worktree_hygiene",
                        "WARN",
                        f"advisory: stale={stale_cnt}, corrupt={corrupt_cnt}, orphaned={orphaned_cnt}",
                    )
    except Exception as exc:  # noqa: BLE001
        add_check(
            "registry_worktree_hygiene",
            "WARN",
            f"advisory: hygiene check error ({type(exc).__name__}: {exc})",
        )

    # 8. Optional external peer reviewers (never FAIL when disabled or unavailable)
    try:
        pr_mod = _load_script_module("peer_reviewer", plugin_root=plugin_root)
        detect_fn = getattr(pr_mod, "detect_peer_reviewers", None) if pr_mod is not None else None
        if callable(detect_fn):
            pr_info = detect_fn(cwd=repo_dir)
            if isinstance(pr_info, dict):
                providers = pr_info.get("providers") or {}
                enabled_names = [
                    name for name, pdata in providers.items()
                    if isinstance(pdata, dict) and pdata.get("enabled")
                ]
                avail_names = [
                    name for name, pdata in providers.items()
                    if isinstance(pdata, dict) and pdata.get("available")
                ]
                if enabled_names:
                    add_check(
                        "peer_reviewers",
                        "PASS",
                        f"enabled: {', '.join(enabled_names)} (available: {', '.join(avail_names) or 'none'})",
                    )
                else:
                    add_check(
                        "peer_reviewers",
                        "PASS",
                        f"optional peer reviewers disabled (available: {', '.join(avail_names) or 'none'})",
                    )
            else:
                add_check("peer_reviewers", "PASS", "peer_reviewer available (status unknown)")
        else:
            add_check("peer_reviewers", "PASS", "optional peer_reviewer module not present (disabled)")
    except Exception as exc:  # noqa: BLE001
        add_check("peer_reviewers", "PASS", f"optional peer_reviewer check skipped ({type(exc).__name__}: {exc})")

    has_fail = any(c["status"] == "FAIL" for c in checks)
    return {
        "ok": not has_fail,
        "checks": checks,
        "repo_toolchains": repo_toolchains_summary,
        "accelerators": accelerators_summary,
    }


def _emit_output(text_or_data: Any, out_path: str | Path | None = None) -> None:
    """Emit text or JSON-serializable data to stdout or UTF-8 (no BOM) file."""
    if isinstance(text_or_data, str):
        rendered = text_or_data
    else:
        rendered = json.dumps(text_or_data, indent=2)
    out_str = str(out_path or "").strip() if out_path is not None else ""
    if out_str:
        dest = Path(out_str).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        content = rendered if rendered.endswith("\n") else rendered + "\n"
        dest.write_text(content, encoding="utf-8")
    else:
        print(rendered)


def _check_unborn_head(repo_dir: Path) -> tuple[bool, str]:
    """Return (is_unborn, detail) for a git repository."""
    try:
        wt = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if wt.returncode != 0 or wt.stdout.strip().lower() != "true":
            return False, "not a git work tree"
        head = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
        if head.returncode != 0:
            return True, "unborn HEAD (0 commits)"
        return False, "HEAD commit present"
    except Exception as exc:
        return False, f"git check failed: {exc}"


def _collect_capabilities(repo_dir: Path, plugin_root: Path) -> dict[str, Any]:
    """Collect installed/repo versions, stale-checkout status, subsystems, and Windows env."""
    import importlib.metadata as _ilm
    import platform as _platform

    try:
        wheel_ver = _ilm.version("fractalpus")
    except Exception:
        wheel_ver = ""
    plugin_ver = get_plugin_version(plugin_root)

    cfg_ops_dir = repo_dir / ".ops"
    lock_ops_dir = repo_dir / ".ops"
    primary_ops_dir: Path | None = None
    used_ops_resolver = False
    try:
        cl_mod = _load_script_module("config_loader", plugin_root=plugin_root)
        resolve_ops_fn = getattr(cl_mod, "resolve_ops_root", None) if cl_mod is not None else None
        if callable(resolve_ops_fn):
            cfg_ops_dir = Path(resolve_ops_fn(repo_dir, filename="fractalpus.json"))
            lock_ops_dir = Path(resolve_ops_fn(repo_dir, filename="fractalpus.lock.json"))
            used_ops_resolver = True
        resolve_primary_fn = getattr(cl_mod, "resolve_primary_repo_root", None) if cl_mod is not None else None
        if callable(resolve_primary_fn):
            primary_root = resolve_primary_fn(repo_dir)
            if primary_root is not None:
                primary_ops_dir = Path(primary_root) / ".ops"
    except Exception:
        pass

    cfg_path = cfg_ops_dir / "fractalpus.json"
    lock_path = lock_ops_dir / "fractalpus.lock.json"
    schema_ver = ""
    lock_ver = ""
    lock_schema_ver = ""
    eff_cfg: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            eff_cfg = _read_json(cfg_path)
            if (
                primary_ops_dir is not None
                and cfg_ops_dir != primary_ops_dir
                and (primary_ops_dir / "fractalpus.json").is_file()
            ):
                primary_cfg = _read_json(primary_ops_dir / "fractalpus.json")
                if isinstance(primary_cfg, dict) and isinstance(eff_cfg, dict):
                    eff_cfg = _deep_merge(primary_cfg, eff_cfg)
            schema_ver = str(eff_cfg.get("schema_version") or "").strip()
        except Exception:
            eff_cfg = {}
    if lock_path.is_file():
        try:
            ldata = _read_json(lock_path)
            lock_ver = str(
                ldata.get("installed_version")
                or ldata.get("lock_version")
                or ldata.get("version")
                or ""
            ).strip()
            lock_schema_ver = str(ldata.get("schema_version") or "").strip()
        except Exception:
            pass
    if not used_ops_resolver and not schema_ver and not lock_ver and not lock_schema_ver:
        try:
            cd_mod = _import_fractalpus_module("capability_discovery")
            resolve_rcv = getattr(cd_mod, "resolve_repo_config_version", None)
            if callable(resolve_rcv):
                rcv = resolve_rcv(repo_dir)
                if isinstance(rcv, dict):
                    schema_ver = str(rcv.get("schema_version") or "").strip()
                    lock_ver = str(rcv.get("lock_version") or "").strip()
                    lock_schema_ver = str(rcv.get("lock_schema_version") or "").strip()
        except Exception:
            pass

    stale_detected = False
    stale_detail = "aligned"
    if lock_ver and plugin_ver and lock_ver != plugin_ver:
        stale_detected = True
        stale_detail = f"lockfile installed_version={lock_ver} != plugin={plugin_ver}"
    elif wheel_ver and plugin_ver and wheel_ver != plugin_ver:
        stale_detected = True
        stale_detail = f"installed wheel={wheel_ver} != plugin checkout={plugin_ver}"
    elif schema_ver and lock_schema_ver and schema_ver != lock_schema_ver:
        stale_detected = True
        stale_detail = f"schema_version mismatch: config={schema_ver} != lock={lock_schema_ver}"

    def _probe_subsystem(candidates: tuple[str, ...]) -> bool:
        import importlib.util as _ilu

        search_dirs = [plugin_root / "scripts", plugin_root / "hooks", plugin_root / "fractalpus"]
        fallback_root = Path(__file__).resolve().parent.parent
        if fallback_root != plugin_root:
            search_dirs.extend([fallback_root / "scripts", fallback_root / "hooks", fallback_root / "fractalpus"])
        for sdir in search_dirs:
            if any((sdir / c).is_file() for c in candidates):
                return True
        for c in candidates:
            stem = Path(c).stem
            for mod_name in (f"fractalpus.{stem}", stem):
                try:
                    if _ilu.find_spec(mod_name) is not None:
                        return True
                except (ImportError, ModuleNotFoundError, ValueError):
                    continue
        return False

    subsystem_specs = {
        "org_bus": ("org_bus.py",),
        "pcp": ("pcp_engine.py", "pcp_render.py", "pcp.py"),
        "gh_board": ("gh_board.py",),
        "roadmap_sync": ("roadmap_sync.py",),
        "smartscripts": ("smart_scripts.py", "smartscripts.py"),
        "jev_gates": ("jev_gates.py",),
        "topology_guard": ("topology_guard.py", "fractal_topology_guard.py"),
        "worktree_gc": ("worktree_ops.py", "worktree_gc.py"),
        "peer_reviewers": ("peer_reviewer.py",),
    }
    # Merge plugin defaults with repo .ops/fractalpus.json safely to derive real enabled state.
    merged_cfg: dict[str, Any] = {}
    try:
        base_cfg = _load_base_config(plugin_root)
        if isinstance(base_cfg, dict):
            merged_cfg = _deep_merge(base_cfg, eff_cfg) if isinstance(eff_cfg, dict) else dict(base_cfg)
    except Exception:
        merged_cfg = dict(eff_cfg) if isinstance(eff_cfg, dict) else {}

    def _subsystem_enabled(name: str, avail: bool) -> tuple[bool, str]:
        if not avail:
            return False, "script not found"
        # Check explicit subsystem config overrides in merged repo+plugin config.
        sub_map = merged_cfg.get("subsystems")
        if isinstance(sub_map, dict) and name in sub_map:
            entry = sub_map[name]
            if isinstance(entry, bool):
                return entry, "module present" if entry else "disabled in config"
            if isinstance(entry, dict) and "enabled" in entry:
                en = bool(entry["enabled"])
                return en, "module present" if en else "disabled in config"
        section = merged_cfg.get(name)
        if isinstance(section, dict) and "enabled" in section:
            en = bool(section["enabled"])
            return en, "module present" if en else "disabled in config"
        features = merged_cfg.get("features")
        if isinstance(features, dict) and name in features:
            fval = features[name]
            if isinstance(fval, bool):
                return fval, "module present" if fval else "disabled in config"
            if isinstance(fval, dict) and "enabled" in fval:
                en = bool(fval["enabled"])
                return en, "module present" if en else "disabled in config"
        return True, "module present"

    subsystems: dict[str, dict[str, Any]] = {}
    for name, candidates in subsystem_specs.items():
        avail = _probe_subsystem(candidates)
        enabled, reason = _subsystem_enabled(name, avail)
        subsystems[name] = {
            "available": avail,
            "enabled": enabled,
            "host_supported": True,
            "reason": reason,
        }

    peer_reviewers_summary: dict[str, Any] = {
        "available": subsystems["peer_reviewers"]["available"],
        "enabled": False,
        "reason": "peer_reviewer module not present" if not subsystems["peer_reviewers"]["available"] else "disabled",
        "providers": {},
        "invoke_hint": "fractalpus peer-review run --scope pr",
    }
    try:
        pr_mod = _load_script_module("peer_reviewer", plugin_root=plugin_root)
        detect_fn = getattr(pr_mod, "detect_peer_reviewers", None) if pr_mod is not None else None
        if callable(detect_fn):
            pr_info = detect_fn(cwd=repo_dir)
            if isinstance(pr_info, dict):
                providers = pr_info.get("providers") or {}
                enabled_any = bool(
                    pr_info.get("enabled")
                    or any(isinstance(p, dict) and p.get("enabled") for p in providers.values())
                )
                avail_any = bool(
                    subsystems["peer_reviewers"]["available"]
                    or any(isinstance(p, dict) and p.get("available") for p in providers.values())
                )
                reason = str(
                    pr_info.get("reason")
                    or ("enabled" if enabled_any else "disabled")
                )
                peer_reviewers_summary = {
                    "available": avail_any,
                    "enabled": enabled_any,
                    "reason": reason,
                    "providers": providers,
                    "invoke_hint": "fractalpus peer-review run --scope pr",
                }
    except Exception:
        pass
    subsystems["peer_reviewers"].update(peer_reviewers_summary)

    is_win = os.name == "nt"
    safe_dir_ok = True

    return {
        "installed_version": {"wheel": wheel_ver, "plugin": plugin_ver},
        "repo_config_version": {
            "schema_version": schema_ver,
            "lock_version": lock_ver,
            "lock_schema_version": lock_schema_ver,
        },
        "stale_checkout_detected": stale_detected,
        "stale_checkout_detail": stale_detail,
        "subsystems": subsystems,
        "peer_reviewers": peer_reviewers_summary,
        "windows_env": {
            "os": _platform.system(),
            "is_windows": is_win,
            "python_utf8": sys.getdefaultencoding(),
            "powershell_hint": (
                "PowerShell 5.1 '>' uses UTF-16LE BOM; use --out <path> for UTF-8 (no BOM)"
                if is_win
                else ""
            ),
            "safe_directory_ok": safe_dir_ok,
            "symlinks_supported": hasattr(os, "symlink"),
            "git_available": shutil.which("git") is not None,
        },
    }


def cmd_capabilities(args: argparse.Namespace) -> int:
    _cd_mod = _import_fractalpus_module("capability_discovery")
    probe_environment = _cd_mod.probe_environment

    repo_dir = Path(args.repo).expanduser().resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
    plugin_root = find_plugin_root()
    payload = _collect_capabilities(repo_dir, plugin_root)
    payload["capability_discovery"] = probe_environment(repo_dir)
    exit_code = 0
    if payload.get("stale_checkout_detected"):
        exit_code = 1

    has_probe_failure = False
    lp_ok = True
    if getattr(args, "verify_live", False):
        _lp_mod = _import_fractalpus_module("live_probes")
        lp = _lp_mod.run_live_probes(
            repo_root=repo_dir,
            include_network=bool(getattr(args, "live_network", False)),
        )
        payload["live_probes"] = lp
        summary = (lp.get("summary") if isinstance(lp, dict) else None) or {}
        probes = (lp.get("probes") if isinstance(lp, dict) else None) or []
        has_probe_failure = (
            int(summary.get("FAILED", 0) or 0) > 0
            or int(summary.get("TIMED_OUT", 0) or 0) > 0
            or any(
                isinstance(p, dict) and p.get("status") in ("FAILED", "TIMED_OUT")
                for p in probes
            )
        )
        lp_ok = bool(lp.get("ok")) if isinstance(lp, dict) and "ok" in lp else (not has_probe_failure)
        if has_probe_failure:
            exit_code = 1

    out_path = getattr(args, "out", None)
    if getattr(args, "json", False):
        _emit_output(payload, out_path)
    else:
        iv = payload["installed_version"]
        lines = [
            f"Fractalpus capabilities (plugin={iv['plugin']}, wheel={iv['wheel'] or 'uninstalled'})",
            f"Stale checkout: {payload['stale_checkout_detected']} ({payload['stale_checkout_detail']})",
            "Subsystems:",
        ]
        for sname, sinfo in payload["subsystems"].items():
            lines.append(f"  {sname:16s} available={sinfo['available']} enabled={sinfo['enabled']} ({sinfo['reason']})")
        if "live_probes" in payload:
            lines.append(f"Live probes: ok={lp_ok}")
        _emit_output("\n".join(lines), out_path)
    return exit_code


def cmd_doctor(args: argparse.Namespace) -> int:
    _doc_mod = _import_fractalpus_module("doctor")
    _run_v3_doctor = _doc_mod.run_doctor

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    plugins_dir = Path(args.plugins_dir).expanduser().resolve() if args.plugins_dir else _default_plugins_parent_dir()
    fixed_actions: list[str] = []
    fix_mode = bool(getattr(args, "fix", False))
    if fix_mode:
        plugin_root = Path(__file__).resolve().parent.parent
        ops_dir = repo_dir / ".ops"
        if ops_dir.is_dir():
            lock_path, lockfile_written = _sync_repo_lockfile(repo_dir, plugin_root)
            if lockfile_written:
                fixed_actions.append(f"synced {lock_path} installed_version={_read_json(lock_path).get('installed_version', '')}")
        if plugins_dir.is_dir():
            for entry in sorted(plugins_dir.iterdir()):
                if not entry.is_dir() or entry.name == "fractalpus":
                    continue
                if entry.name.startswith(".fractalpus.staging-") or (
                    entry.name.startswith(".") and ".staging-" in entry.name
                ):
                    shutil.rmtree(entry, ignore_errors=True)
                    fixed_actions.append(f"removed orphaned staging dir {entry}")
    if fix_mode:
        v3_report = _run_v3_doctor(
            repo_dir,
            fix=True,
            plugins_dir=plugins_dir,
        )
        result = _run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)
    else:
        result = _run_doctor_checks(repo_dir=repo_dir, plugins_dir=plugins_dir)
        v3_report = _run_v3_doctor(
            repo_dir,
            fix=False,
            plugins_dir=plugins_dir,
        )
    checks = list(result.get("checks") or [])
    existing_names = {c.get("name") for c in checks if isinstance(c, dict)}
    for v3c in v3_report.get("checks") or []:
        cid = str(v3c.get("id") or "")
        if not cid or cid in existing_names:
            continue
        raw_st = str(v3c.get("status") or "ok").lower()
        mapped_status = {
            "ok": "PASS",
            "fixed": "PASS",
            "warn": "WARN",
            "error": "FAIL",
            "confirm_required": "WARN",
        }.get(raw_st, "WARN")
        checks.append(
            {
                "name": cid,
                "id": cid,
                "status": mapped_status,
                "detail": str(v3c.get("symptom") or ""),
                "remediation": str(v3c.get("remediation") or ""),
            }
        )
    result["checks"] = checks
    result["v3_doctor"] = v3_report
    result["duration_ms"] = v3_report.get("duration_ms")
    if fix_mode:
        result["fixed_actions"] = fixed_actions
    v3_exit_code = int(v3_report.get("exit_code", 0) or 0)
    v3_has_error = (v3_exit_code == 2) or any(
        isinstance(c, dict) and str(c.get("status") or "").lower() == "error"
        for c in (v3_report.get("checks") or [])
    )
    if v3_has_error:
        result["ok"] = False
    ok = bool(result["ok"])
    out_path = getattr(args, "out", None)
    if args.json:
        _emit_output(result, out_path)
    else:
        lines = [f"[{c['status']:4s}] {c['name']:18s} - {c['detail']}" for c in checks]
        if fixed_actions:
            for act in fixed_actions:
                lines.append(f"[FIX ] {act}")
        lines.append(f"Result: {'OK' if ok else 'FAIL'}")
        _emit_output("\n".join(lines), out_path)
    return 0 if ok else (2 if v3_has_error else 1)


def cmd_metrics(args: argparse.Namespace) -> int:
    if getattr(args, "routing", False):
        routing_mod = _load_script_module("routing_bandit")
        if routing_mod is None:
            msg = "Routing bandit module (scripts/routing_bandit.py) is unavailable"
            if getattr(args, "json", False):
                print(json.dumps({"error": msg}))
            else:
                print(f"error: {msg}", file=sys.stderr)
            return 1
        ledger_arg = str(getattr(args, "ledger", "") or "").strip()
        summarize_fn = getattr(routing_mod, "summarize_ledger", None)
        if callable(summarize_fn):
            summary = summarize_fn(ledger_arg or None)
            if getattr(args, "json", False):
                print(json.dumps(summary, indent=2))
            else:
                fmt_fn = getattr(routing_mod, "format_summary_text", None)
                if callable(fmt_fn):
                    print(fmt_fn(summary))
                else:
                    print(json.dumps(summary, indent=2))
            return 0
        forwarded_routing: list[str] = ["summary"]
        if ledger_arg:
            forwarded_routing.extend(["--ledger", ledger_arg])
        if getattr(args, "json", False):
            forwarded_routing.append("--json")
        return _dispatch_script_main(
            "routing_bandit",
            forwarded_routing,
            prog_label="fractalpus metrics --routing",
            pass_argv=True,
        )

    rsi_metrics_mod = _try_load_rsi_metrics_module()
    main_fn = getattr(rsi_metrics_mod, "main", None) if rsi_metrics_mod is not None else None
    if not callable(main_fn):
        msg = "RSI metrics module (scripts/rsi_metrics.py) is unavailable"
        if getattr(args, "json", False):
            print(json.dumps({"error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    forwarded: list[str] = []
    if args.ops_dir:
        forwarded.extend(["--ops-dir", str(args.ops_dir)])
    if args.json:
        forwarded.append("--json")
    elif args.markdown:
        forwarded.append("--markdown")
    out_path = getattr(args, "out", "")
    if out_path:
        forwarded.extend(["--out", str(out_path)])
    min_samples = getattr(args, "min_samples", None)
    if min_samples is not None:
        forwarded.extend(["--min-samples", str(min_samples)])
    if getattr(args, "self_test", False):
        forwarded.append("--self-test")
    return int(main_fn(forwarded))


def _normalize_exit_code(code: Any) -> int:
    if code is None:
        return 0
    if isinstance(code, bool):
        return int(code)
    if isinstance(code, int):
        return code
    return 1


def _dispatch_script_main(
    module_name: str,
    forwarded: list[str],
    *,
    prog_label: str,
    pass_argv: bool = True,
) -> int:
    """Shared passthrough helper for sibling CLI scripts."""
    mod = _load_script_module(module_name)
    main_fn = getattr(mod, "main", None) if mod is not None else None
    if not callable(main_fn):
        print(f"error: scripts/{module_name}.py is unavailable", file=sys.stderr)
        return 1
    prev_argv = sys.argv
    sys.argv = [prog_label, *forwarded]
    try:
        if pass_argv:
            return _normalize_exit_code(main_fn(forwarded))
        return _normalize_exit_code(main_fn())
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)
    finally:
        sys.argv = prev_argv


def _dispatch_board(forwarded: list[str]) -> int:
    return _dispatch_script_main("gh_board", forwarded, prog_label="fractalpus board", pass_argv=True)


_BUS_WATCH_PATH_FLAGS: frozenset[str] = frozenset({
    "--manifest",
    "--registry-json",
    "--shifts-dir",
    "--events-out",
    "--calibration-out",
    "--ops-dir",
    "--state-file",
    "--out",
})


def _normalize_bus_forwarded_args(
    forwarded: list[str],
    *,
    cwd: Path | None = None,
) -> tuple[list[str], Path | None]:
    """Harmonize `fractalpus bus` wrapper flags before forwarding to `org_bus`."""
    end_before_sep = forwarded.index("--") if "--" in forwarded else len(forwarded)
    before_sep = forwarded[:end_before_sep]
    after_sep = forwarded[end_before_sep:]
    subcmd = next((tok for tok in before_sep if not tok.startswith("-")), None)

    if subcmd == "launch-one":
        has_registry_json = any(
            tok == "--registry-json" or tok.startswith("--registry-json=")
            for tok in before_sep
        )
        normalized: list[str] = []
        i = 0
        while i < len(before_sep):
            tok = before_sep[i]
            if tok == "--registry-out":
                if has_registry_json:
                    i += 2 if i + 1 < len(before_sep) else 1
                    continue
                normalized.append("--registry-json")
                i += 1
                continue
            if tok.startswith("--registry-out="):
                if has_registry_json:
                    i += 1
                    continue
                normalized.append("--registry-json=" + tok[len("--registry-out="):])
                i += 1
                continue
            normalized.append(tok)
            i += 1
        return (normalized + after_sep, None)

    if subcmd == "watch":
        has_help = any(tok in ("-h", "--help") for tok in before_sep)
        repo_root: Path | None = None
        stripped: list[str] = []
        i = 0
        while i < len(before_sep):
            tok = before_sep[i]
            if tok == "--repo-root":
                if i + 1 >= len(before_sep) or (has_help and before_sep[i + 1] in ("-h", "--help")):
                    if not has_help:
                        raise ValueError("error: --repo-root requires a directory path")
                    i += 1
                    continue
                raw_val = before_sep[i + 1]
                if not raw_val.strip():
                    if not has_help:
                        raise ValueError("error: --repo-root requires a directory path")
                    i += 2
                    continue
                repo_root = Path(raw_val)
                i += 2
                continue
            if tok.startswith("--repo-root="):
                raw_val = tok[len("--repo-root="):]
                if not raw_val.strip():
                    if not has_help:
                        raise ValueError("error: --repo-root requires a directory path")
                    i += 1
                    continue
                repo_root = Path(raw_val)
                i += 1
                continue
            stripped.append(tok)
            i += 1

        if repo_root is None:
            return (stripped + after_sep, None)

        base_cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
        resolved_args: list[str] = []
        j = 0
        while j < len(stripped):
            tok = stripped[j]
            if tok in _BUS_WATCH_PATH_FLAGS and j + 1 < len(stripped):
                resolved_args.append(tok)
                val = stripped[j + 1]
                if val and not Path(val).is_absolute():
                    val = str((base_cwd / val).resolve())
                resolved_args.append(val)
                j += 2
                continue
            flag, eq, val = tok.partition("=")
            if eq and flag in _BUS_WATCH_PATH_FLAGS:
                if val and not Path(val).is_absolute():
                    resolved_args.append(f"{flag}={(base_cwd / val).resolve()}")
                else:
                    resolved_args.append(tok)
                j += 1
                continue
            resolved_args.append(tok)
            j += 1
        return (resolved_args + after_sep, repo_root)

    return (list(forwarded), None)


def _dispatch_bus(forwarded: list[str]) -> int:
    try:
        normalized, repo_root = _normalize_bus_forwarded_args(forwarded, cwd=Path.cwd())
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if repo_root is not None:
        target_dir = repo_root.expanduser().resolve()
        if not target_dir.is_dir():
            print(f"error: --repo-root directory does not exist: {repo_root}", file=sys.stderr)
            return 2
        prev_cwd = Path.cwd()
        os.chdir(target_dir)
        try:
            return _dispatch_script_main("org_bus", normalized, prog_label="fractalpus bus", pass_argv=False)
        finally:
            os.chdir(prev_cwd)
    return _dispatch_script_main("org_bus", normalized, prog_label="fractalpus bus", pass_argv=False)


def _dispatch_train(forwarded: list[str]) -> int:
    if forwarded and forwarded[0] == "autopilot":
        autopilot_main = _import_fractalpus_module("train_autopilot").main
        return _dispatch_module_main(autopilot_main, forwarded)
    if forwarded and forwarded[0] == "release":
        release_main = _import_fractalpus_module("release_train").main
        return _dispatch_module_main(release_main, forwarded[1:])
    return _dispatch_script_main("merge_train", forwarded, prog_label="fractalpus train", pass_argv=True)


def _invoke_module_main_with_prog(
    module_obj: Any,
    main_fn: Any,
    forwarded: list[str],
    *,
    prog_label: str,
) -> int:
    """Invoke *main_fn(forwarded)* with normalized argparse ``prog`` label."""
    prev_argv = sys.argv
    patched: list[tuple[str, Any]] = []
    if module_obj is not None:
        for attr_name in ("build_parser", "_build_parser"):
            orig_builder = getattr(module_obj, attr_name, None)
            if not callable(orig_builder):
                continue

            def _wrapped_builder(
                *b_args: Any,
                _orig: Any = orig_builder,
                _prog: str = prog_label,
                **b_kwargs: Any,
            ) -> Any:
                built_parser = _orig(*b_args, **b_kwargs)
                if hasattr(built_parser, "prog"):
                    built_parser.prog = _prog
                return built_parser

            setattr(module_obj, attr_name, _wrapped_builder)
            patched.append((attr_name, orig_builder))
    sys.argv = [prog_label, *forwarded]
    try:
        return _normalize_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)
    finally:
        sys.argv = prev_argv
        for attr_name, orig_builder in patched:
            setattr(module_obj, attr_name, orig_builder)


def _dispatch_graveyard(forwarded: list[str]) -> int:
    mod = _load_script_module("graveyard_graph")
    main_fn = getattr(mod, "main", None) if mod is not None else None
    if not callable(main_fn):
        print("error: scripts/graveyard_graph.py is unavailable", file=sys.stderr)
        return 1
    return _invoke_module_main_with_prog(mod, main_fn, forwarded, prog_label="fractalpus graveyard")


def _dispatch_smartscripts(forwarded: list[str]) -> int:
    ss_mod = _import_fractalpus_module("smartscripts.__main__")
    return _invoke_module_main_with_prog(ss_mod, ss_mod.main, forwarded, prog_label="fractalpus smartscripts")


def _dispatch_pheromones(forwarded: list[str]) -> int:
    ph_main = _import_fractalpus_module("pheromones").main
    return _dispatch_module_main(ph_main, forwarded)


def _dispatch_race(forwarded: list[str]) -> int:
    return _dispatch_script_main("speculative_race", forwarded, prog_label="fractalpus race", pass_argv=True)


def _dispatch_watch(forwarded: list[str]) -> int:
    mod = _load_script_module("jev_watch")
    main_fn = getattr(mod, "main", None) if mod is not None else None
    if not callable(main_fn):
        print(
            json.dumps({"ok": False, "error": "jev_watch is unavailable (scripts/jev_watch.py not found)"}),
            file=sys.stderr,
        )
        return 1
    try:
        return _normalize_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def _dispatch_crosscheck(forwarded: list[str]) -> int:
    mod = _load_script_module("behavioral_crosscheck")
    main_fn = getattr(mod, "main", None) if mod is not None else None
    if not callable(main_fn):
        print(
            json.dumps({
                "ok": False,
                "verdict": "inconclusive_env_error",
                "error": "behavioral_crosscheck is unavailable (scripts/behavioral_crosscheck.py not found)",
            }),
            file=sys.stderr,
        )
        return 3
    try:
        return _normalize_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def _dispatch_vitals(forwarded: list[str]) -> int:
    mod = _load_script_module("org_vitals")
    main_fn = getattr(mod, "main", None) if mod is not None else None
    if not callable(main_fn):
        print(
            json.dumps({"ok": False, "error": "org_vitals is unavailable (scripts/org_vitals.py not found)"}),
            file=sys.stderr,
        )
        return 1
    try:
        return _normalize_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def _dispatch_ci_local(forwarded: list[str]) -> int:
    from fractalpus.ci_local import main as ci_local_main

    try:
        return _normalize_exit_code(ci_local_main(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def _dispatch_exorcise(forwarded: list[str]) -> int:
    from fractalpus.exorcist import main as exorcist_main

    try:
        return _normalize_exit_code(exorcist_main(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def _dispatch_oss_shield(forwarded: list[str]) -> int:
    return _dispatch_script_main(
        "oss_shield_check",
        forwarded,
        prog_label="fractalpus oss-shield",
        pass_argv=True,
    )


_PASSTHROUGH_DISPATCH = {
    "bus": _dispatch_bus,
    "board": _dispatch_board,
    "train": _dispatch_train,
    "watch": _dispatch_watch,
    "crosscheck": _dispatch_crosscheck,
    "vitals": _dispatch_vitals,
    "ci-local": _dispatch_ci_local,
    "exorcise": _dispatch_exorcise,
    "oss-shield": _dispatch_oss_shield,
    "shadow-rsi": lambda argv: cmd_shadow_rsi(argparse.Namespace(shadow_rsi_args=argv)),
    "experiment-scientist": lambda argv: cmd_experiment_scientist(argparse.Namespace(experiment_scientist_args=argv)),
    "topology": lambda argv: cmd_topology(argparse.Namespace(topology_args=argv)),
    "causal-replay": lambda argv: cmd_causal_replay(argparse.Namespace(causal_replay_args=argv)),
    "proof-verify": lambda argv: cmd_proof_verify(argparse.Namespace(proof_verify_args=argv)),
    "autocurriculum": lambda argv: cmd_autocurriculum(argparse.Namespace(autocurriculum_args=argv)),
    "stigmergy": lambda argv: cmd_stigmergy(argparse.Namespace(stigmergy_args=argv)),
    "graveyard": _dispatch_graveyard,
    "smartscripts": _dispatch_smartscripts,
    "pheromones": _dispatch_pheromones,
    "race": _dispatch_race,
}


def cmd_bus(args: argparse.Namespace) -> int:
    return _dispatch_bus(list(getattr(args, "bus_args", []) or []))


def cmd_board(args: argparse.Namespace) -> int:
    return _dispatch_board(list(getattr(args, "board_args", []) or []))


def cmd_train(args: argparse.Namespace) -> int:
    return _dispatch_train(list(getattr(args, "train_args", []) or []))


def cmd_watch(args: argparse.Namespace) -> int:
    return _dispatch_watch(list(getattr(args, "watch_args", []) or []))


def cmd_ci_local(args: argparse.Namespace) -> int:
    return _dispatch_ci_local(list(getattr(args, "ci_local_args", []) or []))


def cmd_oss_shield(args: argparse.Namespace) -> int:
    return _dispatch_oss_shield(list(getattr(args, "oss_shield_args", []) or []))


def cmd_crosscheck(args: argparse.Namespace) -> int:
    return _dispatch_crosscheck(list(getattr(args, "crosscheck_args", []) or []))


def cmd_vitals(args: argparse.Namespace) -> int:
    return _dispatch_vitals(list(getattr(args, "vitals_args", []) or []))


def cmd_shadow_rsi(args: argparse.Namespace) -> int:
    shadow_rsi_main = _import_fractalpus_module("rsi.daemon").main

    return int(shadow_rsi_main(list(getattr(args, "shadow_rsi_args", []) or [])))


def cmd_experiment_scientist(args: argparse.Namespace) -> int:
    forwarded = list(getattr(args, "experiment_scientist_args", []) or [])
    experiment_scientist_main = _import_fractalpus_module("rsi.experiment").main

    if "--self-test" in forwarded:
        print(json.dumps({"ok": True, "module": "fractalpus.rsi.experiment", "callable": callable(experiment_scientist_main)}))
        return 0
    try:
        return _normalize_exit_code(experiment_scientist_main(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def _dispatch_module_main(module_main: Any, forwarded: list[str]) -> int:
    try:
        return _normalize_exit_code(module_main(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def cmd_causal_replay(args: argparse.Namespace) -> int:
    causal_replay_main = _import_fractalpus_module("causal_replay").main

    return _dispatch_module_main(causal_replay_main, list(getattr(args, "causal_replay_args", []) or []))


def cmd_proof_verify(args: argparse.Namespace) -> int:
    proof_verifier_main = _import_fractalpus_module("proof_verifier").main

    return _dispatch_module_main(proof_verifier_main, list(getattr(args, "proof_verify_args", []) or []))


def cmd_autocurriculum(args: argparse.Namespace) -> int:
    import importlib

    autocurriculum_mod = importlib.import_module("benchmarks.azr_autocurriculum_w21c")
    autocurriculum_main = getattr(autocurriculum_mod, "main", None)
    if not callable(autocurriculum_main):
        print(json.dumps({"ok": False, "error": "benchmarks.azr_autocurriculum_w21c.main not available"}))
        return 1
    return _dispatch_module_main(autocurriculum_main, list(getattr(args, "autocurriculum_args", []) or []))


def cmd_stigmergy(args: argparse.Namespace) -> int:
    stigmergy_main = _import_fractalpus_module("pheromones").main

    return _dispatch_module_main(stigmergy_main, list(getattr(args, "stigmergy_args", []) or []))


def cmd_topology(args: argparse.Namespace) -> int:
    forwarded = list(getattr(args, "topology_args", []) or [])
    topology_main = _import_fractalpus_module("topology_router").main

    try:
        return _normalize_exit_code(topology_main(forwarded))
    except SystemExit as exc:
        return _normalize_exit_code(exc.code)


def cmd_quorum(args: argparse.Namespace) -> int:
    from fractalpus.quorum_policy import FreshnessGate, IntegrityCheck, PolicyGate, QuorumBallot

    subcmd = str(getattr(args, "quorum_command", ""))
    if subcmd == "freshness":
        if args.expected_hash:
            res = FreshnessGate.check(args.path, args.expected_hash)
            print(json.dumps({"status": res.status.value, "path": str(res.path), "expected_hash": res.expected_hash, "actual_hash": res.actual_hash, "detail": res.detail}))
            return 0 if res.status.value == "fresh" else 1
        digest = FreshnessGate.compute_hash(args.path)
        print(json.dumps({"path": args.path, "sha256": digest}))
        return 0
    if subcmd == "ballot":
        raw_votes = str(args.votes)
        vp = Path(raw_votes)
        votes_data = json.loads(vp.read_text(encoding="utf-8")) if vp.exists() and vp.is_file() else json.loads(raw_votes)
        ballot = QuorumBallot(
            min_voters=int(args.min_voters),
            require_diverse_models=not bool(args.no_diverse_models),
            quorum_ratio=float(args.quorum_ratio),
        )
        for item in votes_data:
            ballot.cast_vote(
                voter_id=str(item["voter_id"]),
                model=str(item.get("model", "unknown")),
                approve=bool(item.get("approve", False)),
                reason=str(item.get("reason", "")),
            )
        tally = ballot.tally()
        print(json.dumps({"outcome": tally.outcome.value, "approve_count": tally.approve_count, "reject_count": tally.reject_count, "total_voters": tally.total_voters, "distinct_models": tally.distinct_models, "reason": tally.reason}))
        return 0 if tally.outcome.value == "passed" else 1
    if subcmd == "policy-path":
        roots = list(args.roots) if args.roots else [Path.cwd().resolve()]
        gate = PolicyGate(allowed_roots=roots, allowed_commands=())
        dec = gate.check_path(args.path, context=str(args.context or ""))
        print(json.dumps({"allowed": dec.allowed, "reason": dec.reason, "target": dec.target}))
        return 0 if dec.allowed else 1
    if subcmd == "policy-cmd":
        allow_cmds = list(args.allow_cmds) if args.allow_cmds else []
        gate = PolicyGate(allowed_roots=[Path.cwd().resolve()], allowed_commands=allow_cmds)
        dec = gate.check_command(list(args.cmd_argv or []), context=str(args.context or ""))
        print(json.dumps({"allowed": dec.allowed, "reason": dec.reason, "target": dec.target}))
        return 0 if dec.allowed else 1
    if subcmd == "integrity":
        p = Path(args.path)
        rep = IntegrityCheck.check_python_source(p.read_text(encoding="utf-8"), filename=str(p))
        issues = [{"line": i.line, "kind": i.kind, "symbol": i.symbol, "detail": i.detail} for i in rep.issues]
        print(json.dumps({"passed": rep.passed, "issue_count": len(issues), "issues": issues}))
        return 0 if rep.passed else 1
    return 2


# ---------------------------------------------------------------------------
# `fractalpus top` — Pure-Python (<2s) human-first live conversation tree
# ---------------------------------------------------------------------------

_RETIRED_STATUSES: frozenset[str] = frozenset({
    "retired",
    "archived",
    "done",
    "completed",
    "closed",
})


def _parse_iso_utc(raw: str | None) -> _dt.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.astimezone(_dt.timezone.utc)


def _format_age_short(
    ts_iso: str | None,
    *,
    now_dt: _dt.datetime | None = None,
) -> str:
    """Format elapsed age from an ISO-8601 timestamp as '12s', '4m', '2h', '3d', or '?'."""
    dt = _parse_iso_utc(ts_iso)
    if dt is None:
        return "?"
    ref = now_dt or _dt.datetime.now(_dt.timezone.utc)
    secs = max(0, int((ref - dt).total_seconds()))
    if secs < 60:
        return f"{secs}s"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m"
    hours = mins // 60
    if hours < 48:
        return f"{hours}h"
    days = hours // 24
    return f"{days}d"


def _compute_budget_pill(
    steps: int | None,
    age_hours: float | None,
    budgets: dict[str, Any] | None = None,
) -> str:
    """Compute GREEN/YELLOW/RED shift budget pill without faking unknown steps as 0."""
    b = budgets or {}
    yellow_steps = int(b.get("yellow_steps", 160))
    red_steps = int(b.get("red_steps", 280))
    yellow_age = float(b.get("yellow_age_hours", 4.0))
    red_age = float(b.get("red_age_hours", 8.0))
    if steps is not None:
        if steps >= red_steps:
            return "RED"
        if steps >= yellow_steps:
            return "YELLOW"
    if age_hours is not None:
        if age_hours >= red_age:
            return "RED"
        if age_hours >= yellow_age:
            return "YELLOW"
    return "GREEN"


def _safe_read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        data = _read_json(path)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _merge_node_fields(target: dict[str, Any], incoming: dict[str, Any]) -> None:
    for key, val in incoming.items():
        if val is None or val == "":
            continue
        if key not in target or target[key] in (None, ""):
            target[key] = val


def _ingest_conversation_entry(
    nodes: dict[str, dict[str, Any]],
    entry: dict[str, Any],
    *,
    source_path: Path,
) -> None:
    cid = str(entry.get("conversation_id") or "").strip()
    if not cid:
        return
    node = nodes.setdefault(cid, {"conversation_id": cid})
    level = str(entry.get("level") or entry.get("pcp_level") or "").strip().upper()
    role = str(entry.get("role") or entry.get("pcp_role") or "").strip()
    output_dir_raw = str(entry.get("output_dir") or "").strip()
    if not output_dir_raw:
        done_raw = str(entry.get("done_sentinel") or "").strip()
        if done_raw:
            output_dir_raw = str(Path(done_raw).parent)
    rec: dict[str, Any] = {
        "slot": str(entry.get("slot") or "").strip(),
        "title": str(entry.get("title") or "").strip(),
        "level": level,
        "role": role,
        "parent_conversation_id": str(entry.get("parent_conversation_id") or "").strip(),
        "epic_issue": str(entry.get("epic_issue") or "").strip(),
        "ticket_issue": str(entry.get("ticket_issue") or "").strip(),
        "output_dir": output_dir_raw,
        "done_sentinel": str(entry.get("done_sentinel") or "").strip(),
        "status": str(entry.get("status") or "").strip().lower(),
        "launch_utc": str(entry.get("launch_utc") or entry.get("created_utc") or "").strip(),
        "updated_utc": str(entry.get("updated_utc") or "").strip(),
        "pr_number": entry.get("pr_number"),
        "pr_url": str(entry.get("pr_url") or "").strip(),
        "source": source_path.name,
    }
    _merge_node_fields(node, rec)
    if rec["updated_utc"]:
        prev_u = _parse_iso_utc(node.get("updated_utc"))
        cur_u = _parse_iso_utc(rec["updated_utc"])
        if cur_u and (prev_u is None or cur_u > prev_u):
            node["updated_utc"] = rec["updated_utc"]
    if rec["status"] in _RETIRED_STATUSES:
        node["status"] = rec["status"]


def _collect_top_snapshot(
    ops_dir: Path,
    *,
    manifest_path: Path | None = None,
    include_all: bool = False,
    budgets: dict[str, Any] | None = None,
    now_dt: _dt.datetime | None = None,
) -> dict[str, Any]:
    """Read manifests, shift cards, telemetry, and DONE sentinels in pure Python (<2s)."""
    t0 = time.perf_counter()
    ref_now = now_dt or _dt.datetime.now(_dt.timezone.utc)
    nodes: dict[str, dict[str, Any]] = {}

    if manifest_path is not None:
        mdata = _safe_read_json_dict(manifest_path)
        if mdata:
            convs = mdata.get("conversations")
            if isinstance(convs, list):
                for item in convs:
                    if isinstance(item, dict):
                        _ingest_conversation_entry(nodes, item, source_path=manifest_path)
            elif mdata.get("conversation_id"):
                _ingest_conversation_entry(nodes, mdata, source_path=manifest_path)
    elif ops_dir.is_dir():
        for mpath in sorted(ops_dir.glob("MANIFEST_*.json")):
            if not mpath.is_file():
                continue
            mdata = _safe_read_json_dict(mpath)
            if not mdata:
                continue
            convs = mdata.get("conversations")
            if isinstance(convs, list):
                for item in convs:
                    if isinstance(item, dict):
                        _ingest_conversation_entry(nodes, item, source_path=mpath)
        shifts_dir = ops_dir / "shifts"
        if shifts_dir.is_dir():
            for spath in sorted(shifts_dir.glob("*.json")):
                if not spath.is_file():
                    continue
                sdata = _safe_read_json_dict(spath)
                if sdata and sdata.get("conversation_id"):
                    _ingest_conversation_entry(nodes, sdata, source_path=spath)

    # Enrich each node directly from its output_dir (zero recursive walks, zero subprocesses).
    total_count = 0
    active_count = 0
    retired_count = 0
    result_nodes: list[dict[str, Any]] = []

    for cid, node in nodes.items():
        total_count += 1
        out_dir_str = str(node.get("output_dir") or "").strip()
        done_sentinel_str = str(node.get("done_sentinel") or "").strip()
        done_path: Path | None = None
        if done_sentinel_str:
            cand = Path(done_sentinel_str)
            if cand.is_file():
                done_path = cand
        if done_path is None and out_dir_str:
            cand = Path(out_dir_str) / "DONE.json"
            if cand.is_file():
                done_path = cand

        is_retired = bool(done_path is not None or str(node.get("status") or "").lower() in _RETIRED_STATUSES)
        if done_path is not None:
            ddata = _safe_read_json_dict(done_path)
            if ddata:
                if ddata.get("pr_number") and not node.get("pr_number"):
                    node["pr_number"] = ddata.get("pr_number")
                if ddata.get("pr_url") and not node.get("pr_url"):
                    node["pr_url"] = str(ddata.get("pr_url"))
                if ddata.get("status") and not node.get("status"):
                    node["status"] = str(ddata.get("status")).lower()
            try:
                mtime_iso = _dt.datetime.fromtimestamp(done_path.stat().st_mtime, tz=_dt.timezone.utc).isoformat().replace("+00:00", "Z")
                if not node.get("updated_utc"):
                    node["updated_utc"] = mtime_iso
            except OSError:
                pass

        # Read manifest_telemetry_<cid>.json if present in output_dir.
        steps: int | None = None
        compactions: int | None = None
        telem_row: dict[str, Any] = {}
        if out_dir_str:
            telem_path = Path(out_dir_str) / f"manifest_telemetry_{cid}.json"
            if telem_path.is_file():
                tdata = _safe_read_json_dict(telem_path)
                if tdata:
                    for trow in tdata.get("conversations") or []:
                        if isinstance(trow, dict) and str(trow.get("conversation_id") or "") == cid:
                            telem_row = trow
                            raw_steps = trow.get("steps")
                            if isinstance(raw_steps, int) and not isinstance(raw_steps, bool):
                                steps = raw_steps
                            raw_comp = trow.get("compactions")
                            if isinstance(raw_comp, int) and not isinstance(raw_comp, bool):
                                compactions = raw_comp
                            break

        ts_ref = str(node.get("updated_utc") or node.get("launch_utc") or "").strip() or None
        dt_ref = _parse_iso_utc(ts_ref)
        age_seconds: int | None = None
        age_hours: float | None = None
        if dt_ref is not None:
            age_seconds = max(0, int((ref_now - dt_ref).total_seconds()))
            age_hours = round(age_seconds / 3600.0, 2)
        age_label = _format_age_short(ts_ref, now_dt=ref_now)
        budget_pill = _compute_budget_pill(steps, age_hours, budgets)

        # Honest liveness state (F-15):
        # generating | waiting | retrying | stalled | done | retired | unknown
        raw_status = str(node.get("status") or "").strip().lower()
        raw_telem_state = str(telem_row.get("state") or telem_row.get("status") or "").strip().lower()
        stall_sec = 900
        if isinstance(budgets, dict):
            raw_stall = budgets.get("stall_seconds")
            if isinstance(raw_stall, (int, float)) and raw_stall > 0:
                stall_sec = int(raw_stall)
        active_window_sec = 120
        has_retry_signal = bool(
            raw_status in ("retrying", "backoff", "rate_limited")
            or raw_telem_state in ("retrying", "backoff", "rate_limited")
            or node.get("retrying")
            or telem_row.get("retrying")
            or telem_row.get("rate_limited")
            or telem_row.get("backpressure")
        )
        has_waiting_signal = bool(
            raw_status in ("waiting", "parked", "idle")
            or raw_telem_state in ("waiting", "parked", "idle")
            or node.get("waiting_on")
            or node.get("watches")
            or node.get("has_active_children")
        )
        if done_path is not None or raw_status == "done":
            honest_status = "done"
        elif is_retired or raw_status in _RETIRED_STATUSES:
            honest_status = "retired"
        elif has_retry_signal:
            honest_status = "retrying"
        elif raw_status in ("generating", "running", "working") or raw_telem_state in ("generating", "running", "working"):
            honest_status = "generating"
        elif has_waiting_signal:
            honest_status = "waiting"
        elif age_seconds is not None and age_seconds > stall_sec:
            honest_status = "stalled"
        elif age_seconds is not None and age_seconds <= active_window_sec:
            honest_status = "generating"
        elif age_seconds is not None:
            honest_status = "waiting"
        else:
            honest_status = "unknown"

        enriched = {
            "conversation_id": cid,
            "short_id": cid[:8],
            "slot": str(node.get("slot") or ""),
            "title": str(node.get("title") or ""),
            "level": str(node.get("level") or "?"),
            "role": str(node.get("role") or "?"),
            "parent_conversation_id": str(node.get("parent_conversation_id") or ""),
            "epic_issue": str(node.get("epic_issue") or ""),
            "ticket_issue": str(node.get("ticket_issue") or ""),
            "pr_number": node.get("pr_number"),
            "pr_url": str(node.get("pr_url") or ""),
            "status": honest_status,
            "retired": is_retired,
            "steps": steps,
            "compactions": compactions,
            "budget": budget_pill,
            "budget_pill": budget_pill,
            "age_seconds": age_seconds,
            "age_label": age_label,
            "last_activity_utc": ts_ref or "",
        }
        if is_retired:
            retired_count += 1
        else:
            active_count += 1
        if include_all or not is_retired:
            result_nodes.append(enriched)

    result_nodes.sort(key=lambda n: (n["level"], n["slot"] or n["short_id"], n["conversation_id"]))
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "generated_utc": ref_now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "ops_dir": str(ops_dir),
        "active_only": not include_all,
        "counts": {
            "total": total_count,
            "active": active_count,
            "retired": retired_count,
            "shown": len(result_nodes),
        },
        "nodes": result_nodes,
        "elapsed_ms": elapsed_ms,
    }


def _render_top_tree(snapshot: dict[str, Any]) -> str:
    """Render a human-first ASCII parent->child tree from a top snapshot."""
    nodes: list[dict[str, Any]] = list(snapshot.get("nodes") or [])
    counts = snapshot.get("counts") or {}
    mode_txt = "active-only" if snapshot.get("active_only", True) else "all"
    header = (
        f"Fractalpus Top ({mode_txt}: {counts.get('active', 0)} active, "
        f"{counts.get('retired', 0)} retired, {counts.get('total', 0)} total, "
        f"{snapshot.get('elapsed_ms', 0.0):.1f}ms)"
    )
    if not nodes:
        return f"{header}\n  (no conversations to display)"

    by_id: dict[str, dict[str, Any]] = {str(n["conversation_id"]): n for n in nodes}
    children_map: dict[str, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []
    for n in nodes:
        pid = str(n.get("parent_conversation_id") or "")
        if pid and pid in by_id and pid != n["conversation_id"]:
            children_map.setdefault(pid, []).append(n)
        else:
            roots.append(n)

    def _format_node_line(n: dict[str, Any], prefix: str) -> str:
        name = str(n.get("slot") or n.get("short_id") or "?")
        lvl = str(n.get("level") or "?")
        role = str(n.get("role") or "?")
        issue_bits: list[str] = []
        if n.get("ticket_issue"):
            issue_bits.append(f"#{n['ticket_issue']}")
        elif n.get("epic_issue"):
            issue_bits.append(f"#{n['epic_issue']}")
        if n.get("pr_number"):
            issue_bits.append(f"PR#{n['pr_number']}")
        issue_txt = f" {' '.join(issue_bits)}" if issue_bits else ""
        pill = str(n.get("budget_pill") or "GREEN")
        age = str(n.get("age_label") or "?")
        steps = n.get("steps")
        steps_txt = f" ({steps}st)" if isinstance(steps, int) else ""
        return f"{prefix}{name} [{lvl}/{role}]{issue_txt} [{pill}]{steps_txt} {age}"

    lines = [header]
    visited: set[str] = set()

    def _walk(node: dict[str, Any], indent: str, is_last: bool, is_root: bool) -> None:
        cid = str(node["conversation_id"])
        if cid in visited:
            return
        visited.add(cid)
        if is_root:
            connector = ""
            next_indent = ""
        else:
            connector = "`- " if is_last else "|- "
            next_indent = indent + ("   " if is_last else "|  ")
        lines.append(_format_node_line(node, indent + connector))
        kids = children_map.get(cid) or []
        for idx, child in enumerate(kids):
            _walk(child, next_indent, idx == len(kids) - 1, False)

    for r_idx, root in enumerate(roots):
        _walk(root, "", r_idx == len(roots) - 1, True)
    return "\n".join(lines)


def cmd_top(args: argparse.Namespace) -> int:
    watch_sec = getattr(args, "watch", None)
    if watch_sec is not None and watch_sec <= 0:
        print("error: --watch interval must be > 0 seconds", file=sys.stderr)
        return 2

    ops_arg = str(getattr(args, "ops_dir", "") or "").strip()
    if ops_arg:
        ops_dir = Path(ops_arg).expanduser()
    else:
        eff_cfg = _load_effective_config(repo_dir=Path.cwd().resolve())
        cfg_ops = str((eff_cfg.get("paths") or {}).get("ops_runtime_dir") or "").strip()
        ops_dir = Path(cfg_ops).expanduser() if cfg_ops else (Path.cwd().resolve() / ".ops")

    eff_cfg_budgets = _load_effective_config(repo_dir=Path.cwd().resolve()).get("shift_budgets") or {}
    manifest_arg = str(getattr(args, "manifest", "") or "").strip()
    manifest_path = Path(manifest_arg).expanduser() if manifest_arg else None
    include_all = bool(getattr(args, "all", False))
    as_json = bool(getattr(args, "json", False))

    def _emit_once() -> None:
        snap = _collect_top_snapshot(
            ops_dir,
            manifest_path=manifest_path,
            include_all=include_all,
            budgets=eff_cfg_budgets if isinstance(eff_cfg_budgets, dict) else {},
        )
        if as_json:
            _emit_output(snap, getattr(args, "out", None))
        else:
            _emit_output(_render_top_tree(snap), getattr(args, "out", None))

    if watch_sec is None:
        _emit_once()
        return 0

    try:
        while True:
            _emit_once()
            time.sleep(float(watch_sec))
    except KeyboardInterrupt:
        return 0


_CUL_BUILD_HINT = (
    "cargo build --manifest-path crates/fractalpus-cul/Cargo.toml "
    "--release --features windows_live --bin cul_cli"
)
_CUL_TELEMETRY_COMMANDS = frozenset({"operator", "capture", "probe", "topology"})
_CUL_KILL_SWITCH_GATED_COMMANDS = frozenset({"operator", "capture", "probe", "topology"})
_CUL_LIVE_COMMANDS = frozenset({"operator", "capture", "probe", "topology"})
_CUL_KILL_SWITCH_ENV_VAR = "FRACTALPUS_CUL_KILL_SWITCH"
_CUL_KILL_SWITCH_TRUE_VALUES = frozenset({"1", "true", "TRUE"})
_CUL_CULD_ADDR_ENV_VAR = "FRACTALPUS_CULD_ADDR"


def _cul_discover_repo_root(start: Path) -> Path:
    plugin_root = find_plugin_root()
    config_loader = _load_script_module("config_loader", plugin_root=plugin_root)
    if config_loader is not None:
        fn = getattr(config_loader, "find_repo_root", None)
        if callable(fn):
            try:
                found = fn(start)
                if found is not None:
                    return Path(found).resolve()
            except Exception:
                pass
    for anc in (start, *start.parents):
        if (anc / ".ops").is_dir() or (anc / ".git").exists():
            return anc
    return start


def _cul_is_kill_switch_engaged(ks_path: Path) -> bool:
    env_val = os.environ.get(_CUL_KILL_SWITCH_ENV_VAR, "")
    if env_val in _CUL_KILL_SWITCH_TRUE_VALUES:
        return True
    return ks_path.exists()


def _cul_parse_hwnd_int(raw: str) -> int | None:
    s = raw.strip().lower()
    try:
        if s.startswith("0x"):
            return int(s, 16)
        return int(s, 10)
    except ValueError:
        return None


def _cul_hwnd_is_allowlisted(raw_hwnd: str, allowlist: list[str]) -> bool:
    norm = raw_hwnd.strip().lower()
    if not norm:
        return False
    if norm == "owned-demo":
        return True
    norm_int = _cul_parse_hwnd_int(norm)
    for entry in allowlist:
        cand = str(entry).strip().lower()
        if not cand:
            continue
        if cand == norm:
            return True
        if norm_int is not None:
            cand_int = _cul_parse_hwnd_int(cand)
            if cand_int is not None and cand_int == norm_int:
                return True
    return False


def _cul_get_caller_tier() -> str | None:
    for env_key in ("FRACTALPUS_LEVEL", "PCP_LEVEL"):
        val = os.environ.get(env_key, "").strip().upper()
        if val:
            return val
    return None


def _cul_check_authorization(
    args: argparse.Namespace,
    ctx: dict[str, Any],
    command: str,
) -> str | None:
    if command not in _CUL_LIVE_COMMANDS:
        return None
    if not ctx.get("enabled", False):
        return "cul_disabled"

    allowed_tiers = [str(t).strip().upper() for t in ctx.get("allowed_tiers", []) if str(t).strip()]
    if not allowed_tiers:
        return "tier_not_allowed"
    caller_tier = _cul_get_caller_tier()
    if caller_tier is not None and caller_tier not in allowed_tiers:
        return "tier_not_allowed"

    hwnd_allowlist: list[str] = list(ctx.get("hwnd_allowlist") or [])
    raw_hwnd = getattr(args, "hwnd", None)

    if command == "capture":
        target = str(raw_hwnd if raw_hwnd is not None else "owned-demo")
        if not _cul_hwnd_is_allowlisted(target, hwnd_allowlist):
            return "target_not_allowlisted"
    elif command == "operator":
        owned_demo = bool(getattr(args, "owned_window_demo", False))
        if raw_hwnd is not None:
            if not _cul_hwnd_is_allowlisted(str(raw_hwnd), hwnd_allowlist):
                return "target_not_allowlisted"
        elif not owned_demo:
            return "target_not_allowlisted"
    elif command == "probe":
        if raw_hwnd is not None and not _cul_hwnd_is_allowlisted(str(raw_hwnd), hwnd_allowlist):
            return "target_not_allowlisted"

    return None


def _cul_utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _cul_resolve_path(raw: str, repo_root: Path) -> Path:
    p = Path(raw).expanduser()
    if p.is_absolute():
        return p
    return repo_root / p


def _cul_load_context(args: argparse.Namespace) -> dict[str, Any]:
    raw_repo = getattr(args, "cul_repo_root", None)
    repo_root = (
        Path(raw_repo).expanduser().resolve()
        if raw_repo
        else _cul_discover_repo_root(Path.cwd().resolve())
    )
    raw_cfg = getattr(args, "cul_config", None)
    cfg_path = Path(raw_cfg).expanduser().resolve() if raw_cfg else None

    loaded = _try_load_config_module(repo_dir=repo_root, config_path=cfg_path)
    if not isinstance(loaded, dict):
        loaded = _load_base_config(find_plugin_root())
        if cfg_path is not None and cfg_path.is_file():
            loaded = _deep_merge(loaded, _read_json(cfg_path))
    defaults = dict(_FALLBACK_DEFAULT_CONFIG["cul"])
    raw_cul = loaded.get("cul") if isinstance(loaded, dict) else None
    cul_cfg = _deep_merge(defaults, raw_cul) if isinstance(raw_cul, dict) else defaults

    ks_override = getattr(args, "cul_kill_switch_path", None)
    ks_raw = str(ks_override) if ks_override else str(cul_cfg.get("kill_switch_path") or defaults["kill_switch_path"])
    ks_path = _cul_resolve_path(ks_raw, repo_root)

    ol_override = getattr(args, "cul_outcomes_log", None)
    ol_raw = str(ol_override) if ol_override else str(cul_cfg.get("outcomes_log_path") or defaults["outcomes_log_path"])
    ol_path = _cul_resolve_path(ol_raw, repo_root)

    allowed_tiers_raw = cul_cfg.get("allowed_tiers")
    allowed_tiers = [str(x) for x in allowed_tiers_raw] if isinstance(allowed_tiers_raw, list) else list(defaults["allowed_tiers"])
    hwnd_raw = cul_cfg.get("hwnd_allowlist")
    hwnd_allowlist = [str(x) for x in hwnd_raw] if isinstance(hwnd_raw, list) else []
    proc_raw = cul_cfg.get("process_allowlist")
    process_allowlist = [str(x) for x in proc_raw] if isinstance(proc_raw, list) else []
    try:
        max_lease_ttl_sec = int(cul_cfg.get("max_lease_ttl_sec", defaults["max_lease_ttl_sec"]))
    except (TypeError, ValueError):
        max_lease_ttl_sec = int(defaults["max_lease_ttl_sec"])

    raw_culd_addr = getattr(args, "cul_culd_addr", None)
    if not raw_culd_addr:
        raw_culd_addr = os.environ.get(_CUL_CULD_ADDR_ENV_VAR, "").strip() or None

    return {
        "repo_root": repo_root,
        "enabled": bool(cul_cfg.get("enabled", False)),
        "allowed_tiers": allowed_tiers,
        "max_lease_ttl_sec": max_lease_ttl_sec,
        "hwnd_allowlist": hwnd_allowlist,
        "process_allowlist": process_allowlist,
        "kill_switch_path": ks_path,
        "outcomes_log_path": ol_path,
        "as_json": bool(getattr(args, "cul_json", False)),
        "culd_addr_raw": str(raw_culd_addr).strip() if raw_culd_addr else None,
    }


def _cul_resolve_binary(repo_root: Path) -> Path | None:
    from fractalpus.cul.native_probe import resolve_cul_cli_binary

    return resolve_cul_cli_binary(repo_root=repo_root)


def _cul_parse_culd_addr(raw: str) -> tuple[str, int] | None:
    """Parse ``host:port`` (including ``[ipv6]:port``) into ``(host, port)`` or ``None``."""
    text = str(raw or "").strip()
    if not text or ":" not in text:
        return None
    host_raw, port_raw = text.rsplit(":", 1)
    host = host_raw.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    if not host or any(ch.isspace() for ch in host):
        return None
    try:
        port = int(port_raw.strip())
    except ValueError:
        return None
    if port < 1 or port > 65535:
        return None
    return (host, port)


def _cul_probe_culd(host: str, port: int, *, timeout: float = 0.5) -> dict[str, Any]:
    """Probe ``culd`` via persistent loopback client (``PING`` + ``STATUS``)."""
    try:
        mod = _import_fractalpus_module("cul.culd_client")
        client_cls = getattr(mod, "CuldClient")
    except (ImportError, AttributeError):
        from fractalpus.cul.culd_client import CuldClient as client_cls  # type: ignore[no-redef]
    with client_cls(host=host, port=port, timeout=timeout) as client:
        client.ping()
        status = client.status()
    return {
        "connected": True,
        "addr": f"{host}:{port}",
        "status": status,
    }


def _cul_append_outcome(outcomes_path: Path, record: dict[str, Any]) -> None:
    outcomes_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with outcomes_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)


def _cul_build_outcome_record(
    command: str,
    payload: dict[str, Any],
    *,
    exit_code: int | None = None,
) -> dict[str, Any]:
    raw_latency = payload.get("action_latency_ms", 0.0)
    if isinstance(raw_latency, bool) or not isinstance(raw_latency, (int, float)):
        latency = 0.0
    else:
        latency = float(raw_latency)

    record: dict[str, Any] = {
        "timestamp_utc": str(payload.get("timestamp_utc") or _cul_utc_now_iso()),
        "command": str(payload.get("command") or command),
        "backend": str(payload.get("backend") or "unknown"),
        "task_success": bool(payload.get("task_success") is True),
        "action_latency_ms": latency,
        "dirty_rect_hit": bool(payload.get("dirty_rect_hit") is True),
        "preempted": bool(payload.get("preempted") is True),
        "abstained": bool(payload.get("abstained") is True),
    }
    for key in (
        "mode",
        "reason",
        "wndproc_clicks",
        "wndproc_keys",
        "dirty_tiles_count",
        "ok",
        "exit_code",
        "culd_keepalive",
        "culd_fallback",
        "culd_error",
    ):
        if key in payload:
            record[key] = payload[key]
    if exit_code is not None and "exit_code" not in record:
        record["exit_code"] = exit_code
    return record


def _cul_parse_json_stdout(stdout_text: str) -> dict[str, Any] | None:
    stripped = stdout_text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(stripped.splitlines()):
        cand = line.strip()
        if not cand.startswith("{"):
            continue
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def _cul_median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def cmd_cul_kill_switch(args: argparse.Namespace) -> int:
    ctx = _cul_load_context(args)
    ks_path: Path = ctx["kill_switch_path"]
    action = str(args.action)
    if action == "engage":
        ks_path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(ks_path, _cul_utc_now_iso() + "\n")
    elif action == "clear":
        ks_path.unlink(missing_ok=True)
    engaged = _cul_is_kill_switch_engaged(ks_path)
    payload = {
        "command": "kill-switch",
        "action": action,
        "path": str(ks_path),
        "engaged": engaged,
        "ok": True,
    }
    print(json.dumps(payload))
    return 0


def cmd_cul_auth(args: argparse.Namespace) -> int:
    ctx = _cul_load_context(args)
    ks_path: Path = ctx["kill_switch_path"]
    payload = {
        "command": "auth",
        "ok": True,
        "enabled": ctx["enabled"],
        "allowed_tiers": ctx["allowed_tiers"],
        "max_lease_ttl_sec": ctx["max_lease_ttl_sec"],
        "hwnd_allowlist": ctx["hwnd_allowlist"],
        "process_allowlist": ctx["process_allowlist"],
        "kill_switch_path": str(ks_path),
        "kill_switch_engaged": _cul_is_kill_switch_engaged(ks_path),
        "outcomes_log_path": str(ctx["outcomes_log_path"]),
    }
    if ctx["as_json"]:
        print(json.dumps(payload))
    else:
        for k, v in payload.items():
            if k in ("command", "ok"):
                continue
            print(f"{k}: {v}")
    return 0


def cmd_cul_replay(args: argparse.Namespace) -> int:
    ctx = _cul_load_context(args)
    ol_path: Path = ctx["outcomes_log_path"]
    limit = int(getattr(args, "limit", 20))
    records: list[dict[str, Any]] = []
    malformed_lines = 0
    if ol_path.is_file():
        with ol_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError:
                    malformed_lines += 1
                    continue
                if isinstance(parsed, dict):
                    records.append(parsed)
                else:
                    malformed_lines += 1

    count = len(records)
    success_count = sum(1 for r in records if r.get("task_success") is True)
    dirty_hits = sum(1 for r in records if r.get("dirty_rect_hit") is True)
    preemptions = sum(1 for r in records if r.get("preempted") is True)
    abstentions = sum(1 for r in records if r.get("abstained") is True)
    latencies = [
        float(v)
        for r in records
        for v in (r.get("action_latency_ms"),)
        if not isinstance(v, bool) and isinstance(v, (int, float))
    ]
    med_lat = _cul_median(latencies)
    summary = {
        "count": count,
        "success_count": success_count,
        "success_rate": round(success_count / count, 4) if count > 0 else None,
        "p50_latency_ms": round(med_lat, 3) if med_lat is not None else None,
        "dirty_rect_hit_rate": round(dirty_hits / count, 4) if count > 0 else None,
        "preemptions": preemptions,
        "abstentions": abstentions,
        "abstention_rate": round(abstentions / count, 4) if count > 0 else None,
        "malformed_lines": malformed_lines,
    }
    entries = records if limit <= 0 else records[-limit:]
    payload = {
        "command": "replay",
        "ok": True,
        "outcomes_log_path": str(ol_path),
        "summary": summary,
        "entries": entries,
    }
    if ctx["as_json"]:
        print(json.dumps(payload))
    else:
        print(f"outcomes_log_path: {ol_path}")
        print(
            f"count={count} success={success_count} "
            f"success_rate={summary['success_rate']} "
            f"p50_latency_ms={summary['p50_latency_ms']} "
            f"dirty_rect_hit_rate={summary['dirty_rect_hit_rate']} "
            f"preemptions={preemptions} abstentions={abstentions} "
            f"abstention_rate={summary['abstention_rate']} "
            f"malformed_lines={malformed_lines}"
        )
    return 0


def _cul_status_is_unhealthy(parsed: dict[str, Any]) -> bool:
    return (
        parsed.get("ok") is False
        or parsed.get("kill_switch_engaged") is True
        or parsed.get("available") is False
        or parsed.get("ready") is False
        or parsed.get("healthy") is False
        or parsed.get("enabled") is False
    )


def _cul_run_native(args: argparse.Namespace, command: str) -> int:
    ctx = _cul_load_context(args)
    ks_path: Path = ctx["kill_switch_path"]
    ol_path: Path = ctx["outcomes_log_path"]
    as_json: bool = ctx["as_json"]

    # Kill-switch pre-check BEFORE locating or invoking cul_cli.
    if command in _CUL_KILL_SWITCH_GATED_COMMANDS and _cul_is_kill_switch_engaged(ks_path):
        receipt = {
            "command": command,
            "ok": False,
            "backend": "python_gate",
            "task_success": False,
            "action_latency_ms": 0.0,
            "dirty_rect_hit": False,
            "preempted": False,
            "abstained": True,
            "reason": "kill_switch_engaged",
        }
        _cul_append_outcome(ol_path, _cul_build_outcome_record(command, receipt, exit_code=2))
        print(json.dumps(receipt))
        return 2

    # Authorization policy pre-check BEFORE locating or invoking cul_cli.
    auth_reason = _cul_check_authorization(args, ctx, command)
    if auth_reason is not None:
        receipt = {
            "command": command,
            "ok": False,
            "backend": "python_gate",
            "task_success": False,
            "action_latency_ms": 0.0,
            "dirty_rect_hit": False,
            "preempted": False,
            "abstained": True,
            "reason": auth_reason,
        }
        if command in _CUL_TELEMETRY_COMMANDS:
            _cul_append_outcome(ol_path, _cul_build_outcome_record(command, receipt, exit_code=2))
        print(json.dumps(receipt))
        return 2

    # Opt-in culd daemon keep-alive probe (runs ONLY after kill-switch + authorization pass).
    culd_addr_raw: str | None = ctx.get("culd_addr_raw")
    culd_meta: dict[str, Any] = {}
    if culd_addr_raw:
        parsed_addr = _cul_parse_culd_addr(culd_addr_raw)
        if parsed_addr is None:
            culd_meta = {"culd_fallback": True, "culd_error": f"invalid_culd_addr:{culd_addr_raw}"}
        else:
            try:
                probe = _cul_probe_culd(parsed_addr[0], parsed_addr[1])
                if command == "status":
                    culd_meta = {"culd": probe}
                elif command in _CUL_LIVE_COMMANDS:
                    culd_meta = {"culd_keepalive": True, "culd_status": probe["status"]}
            except Exception as exc:
                culd_meta = {"culd_fallback": True, "culd_error": str(exc)}

    cul_bin = _cul_resolve_binary(ctx["repo_root"])
    if cul_bin is None:
        if command == "status" and culd_meta.get("culd", {}).get("connected") is True:
            receipt: dict[str, Any] = {
                "command": command,
                "ok": True,
                "backend": "culd",
                "task_success": True,
                "action_latency_ms": 0.0,
                "dirty_rect_hit": False,
                "preempted": False,
                "abstained": False,
                "reason": "cul_cli_not_found",
                "build_hint": _CUL_BUILD_HINT,
            }
            receipt.update(culd_meta)
            if as_json:
                print(json.dumps(receipt))
            else:
                culd_info = culd_meta["culd"]
                print(f"status: healthy (culd connected at {culd_info['addr']}; cul_cli_not_found)")
            return 0
        receipt = {
            "command": command,
            "ok": False,
            "backend": "python_gate",
            "task_success": False,
            "action_latency_ms": 0.0,
            "dirty_rect_hit": False,
            "preempted": False,
            "abstained": True,
            "reason": "cul_cli_not_found",
            "build_hint": _CUL_BUILD_HINT,
        }
        if culd_meta:
            receipt.update(culd_meta)
        if command in _CUL_TELEMETRY_COMMANDS:
            _cul_append_outcome(ol_path, _cul_build_outcome_record(command, receipt, exit_code=2))
        if as_json:
            print(json.dumps(receipt))
        else:
            print(f"error: cul_cli binary not found. Build with: {_CUL_BUILD_HINT}", file=sys.stderr)
        return 2

    cmd_args: list[str]
    if command == "status":
        cmd_args = ["status", "--kill-switch-path", str(ks_path), "--json"]
    elif command == "topology":
        cmd_args = ["topology", "--json"]
    elif command == "capture":
        hwnd = str(getattr(args, "hwnd", None) or "owned-demo")
        cmd_args = ["capture", "--hwnd", hwnd, "--kill-switch-path", str(ks_path), "--json"]
    elif command == "probe":
        cmd_args = ["probe", "--text", str(args.text)]
        hwnd = getattr(args, "hwnd", None)
        if hwnd:
            cmd_args.extend(["--hwnd", str(hwnd)])
        cmd_args.append("--json")
    elif command == "operator":
        cmd_args = ["operator"]
        if getattr(args, "owned_window_demo", False):
            cmd_args.append("--owned-window-demo")
        hwnd = getattr(args, "hwnd", None)
        if hwnd:
            cmd_args.extend(["--hwnd", str(hwnd)])
        cmd_args.extend(["--kill-switch-path", str(ks_path), "--json"])
        extra = list(getattr(args, "extra_args", None) or [])
        if extra and extra[0] == "--":
            extra = extra[1:]
        cmd_args.extend(extra)
    else:
        raise ValueError(f"Unsupported cul command: {command}")

    argv = [sys.executable, str(cul_bin), *cmd_args] if cul_bin.suffix.lower() == ".py" else [str(cul_bin), *cmd_args]

    try:
        proc = subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        reason = "cul_cli_timeout" if isinstance(exc, subprocess.TimeoutExpired) else "cul_cli_exec_error"
        receipt = {
            "command": command,
            "ok": False,
            "backend": "python_gate",
            "task_success": False,
            "action_latency_ms": 0.0,
            "dirty_rect_hit": False,
            "preempted": False,
            "abstained": True,
            "reason": reason,
            "error": str(exc),
        }
        if command in _CUL_TELEMETRY_COMMANDS:
            _cul_append_outcome(ol_path, _cul_build_outcome_record(command, receipt, exit_code=2))
        print(json.dumps(receipt))
        return 2

    stdout_text = proc.stdout or ""
    if command == "status":
        parsed = _cul_parse_json_stdout(stdout_text)
        unhealthy = parsed is not None and _cul_status_is_unhealthy(parsed)
        if culd_meta and parsed is not None:
            parsed.update(culd_meta)
        if as_json:
            if culd_meta and parsed is not None:
                print(json.dumps(parsed))
            elif stdout_text:
                sys.stdout.write(stdout_text if stdout_text.endswith("\n") else stdout_text + "\n")
            elif proc.stderr:
                sys.stderr.write(proc.stderr)
        elif parsed is not None:
            print(f"status: {'unhealthy' if unhealthy or proc.returncode != 0 else 'healthy'}")
            for key in ("available", "kill_switch_engaged", "enabled", "ready", "reason"):
                if key in parsed and parsed[key] is not None and not isinstance(parsed[key], (dict, list)):
                    print(f"  {key}: {parsed[key]}")
            if culd_meta.get("culd", {}).get("connected") is True:
                print(f"  culd: connected ({culd_meta['culd']['addr']})")
            elif culd_meta.get("culd_fallback"):
                print(f"  culd_fallback: true ({culd_meta.get('culd_error', '')})")
        else:
            if stdout_text:
                sys.stdout.write(stdout_text if stdout_text.endswith("\n") else stdout_text + "\n")
            elif proc.stderr:
                sys.stderr.write(proc.stderr)
        if proc.returncode != 0:
            return int(proc.returncode)
        if unhealthy:
            return 1
        return 0
    if command in _CUL_TELEMETRY_COMMANDS:
        parsed = _cul_parse_json_stdout(stdout_text)
        if parsed is None:
            receipt = {
                "command": command,
                "ok": False,
                "backend": "python_gate",
                "task_success": False,
                "action_latency_ms": 0.0,
                "dirty_rect_hit": False,
                "preempted": False,
                "abstained": True,
                "reason": "cul_cli_invalid_json",
                "exit_code": proc.returncode,
            }
            if culd_meta:
                receipt.update(culd_meta)
            _cul_append_outcome(ol_path, _cul_build_outcome_record(command, receipt, exit_code=2))
            if proc.stderr:
                sys.stderr.write(proc.stderr)
            print(json.dumps(receipt))
            return 2
        if culd_meta:
            parsed.update(culd_meta)
        _cul_append_outcome(ol_path, _cul_build_outcome_record(command, parsed, exit_code=proc.returncode))
        if culd_meta:
            print(json.dumps(parsed))
        elif stdout_text:
            sys.stdout.write(stdout_text if stdout_text.endswith("\n") else stdout_text + "\n")
        return int(proc.returncode)

    if stdout_text:
        sys.stdout.write(stdout_text if stdout_text.endswith("\n") else stdout_text + "\n")
    elif proc.stderr:
        sys.stderr.write(proc.stderr)
    return int(proc.returncode)


def cmd_cul_status(args: argparse.Namespace) -> int:
    return _cul_run_native(args, "status")


def cmd_cul_topology(args: argparse.Namespace) -> int:
    return _cul_run_native(args, "topology")


def cmd_cul_capture(args: argparse.Namespace) -> int:
    return _cul_run_native(args, "capture")


def cmd_cul_probe(args: argparse.Namespace) -> int:
    return _cul_run_native(args, "probe")


def cmd_cul_operator(args: argparse.Namespace) -> int:
    return _cul_run_native(args, "operator")


def _cul_emit_error(command: str, exc: Exception, as_json: bool) -> int:
    if as_json:
        payload: dict[str, Any] = {
            "ok": False,
            "command": command,
            "error_type": exc.__class__.__name__,
            "error": str(exc),
        }
        code = getattr(exc, "code", None)
        if code is not None:
            payload["code"] = code
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        sys.stderr.write(f"error ({command}): {exc.__class__.__name__}: {exc}\n")
    return 1


def _assert_kill_switch_clear(kill_switch_path: str | Path | None = None) -> None:
    """Fail-closed CUL kill-switch check (env var + sentinel file)."""
    from fractalpus.cul.errors import KillSwitchError

    env_val = os.environ.get("FRACTALPUS_CUL_KILL_SWITCH", "").strip().lower()
    if env_val in {"1", "true", "yes", "on", "engaged"}:
        raise KillSwitchError("FRACTALPUS_CUL_KILL_SWITCH is engaged")
    candidates: list[Path] = []
    if kill_switch_path is not None:
        candidates.append(Path(kill_switch_path))
    candidates.append(Path(".ops/cul_kill_switch"))
    for path in candidates:
        if path.exists():
            raise KillSwitchError(f"Kill-switch sentinel file present: {path}")


def cmd_cul_visual_qa(args: argparse.Namespace) -> int:
    ctx = _cul_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    trace_path = getattr(args, "trace_out", None) or ctx["outcomes_log_path"]
    vision_mode = getattr(args, "vision_mode", "jev-pyramid") or "jev-pyramid"
    try:
        _assert_kill_switch_clear(ctx["kill_switch_path"])
        from fractalpus.cul.visual_pr_gate import run_cli_visual_qa

        result = run_cli_visual_qa(
            target=args.target,
            out_path=getattr(args, "out", None),
            db_path=getattr(args, "db", None),
            trace_path=trace_path,
            cul_bin=getattr(args, "cul_bin", None),
            vision_mode=vision_mode,
            kill_switch_path=ctx["kill_switch_path"],
            repo_root=ctx.get("repo_root"),
        )
    except Exception as exc:
        return _cul_emit_error("visual-qa", exc, as_json)

    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(
            f"visual-qa target={result.get('target', args.target)} "
            f"ok={bool(result.get('ok'))} "
            f"vision_mode={result.get('vision_mode', vision_mode)} "
            f"defects_count={result.get('defects_count', '?')} "
            f"screenshot_path={result.get('screenshot_path', '?')} "
            f"out_path={result.get('out_path', getattr(args, 'out', None))}"
        )
    return 0 if bool(result.get("ok")) else 1


def cmd_cul_find(args: argparse.Namespace) -> int:
    ctx = _cul_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        from fractalpus.cul.jev_vision_pyramid import JevVisualPyramid
    except Exception as exc:
        return _cul_emit_error("find", exc, as_json)

    try:
        pyramid = JevVisualPyramid()
        result = pyramid.find_target(args.image, args.query)
        payload = result.to_dict() if hasattr(result, "to_dict") else vars(result)
    except Exception as exc:
        return _cul_emit_error("find", exc, as_json)

    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(
            f"find image={args.image} query={args.query!r} "
            f"found={payload.get('found', payload.get('ok', '?'))} "
            f"bbox={payload.get('bbox', '?')} "
            f"confidence={payload.get('confidence', '?')}"
        )
    return 0 if payload.get("found", payload.get("ok", True)) else 1


def cmd_cul_index(args: argparse.Namespace) -> int:
    ctx = _cul_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        raise RuntimeError("Legacy element index engine was removed in v3; use `fractalpus.cul.element_store`.")
    except Exception as exc:
        return _cul_emit_error("index", exc, as_json)


def cmd_cul_pool(args: argparse.Namespace) -> int:
    ctx = _cul_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        raw_tasks = str(args.tasks)
        tasks_path = Path(raw_tasks)
        tasks_text = tasks_path.read_text(encoding="utf-8") if tasks_path.is_file() else raw_tasks
        tasks = json.loads(tasks_text)
        if not isinstance(tasks, list) or not all(isinstance(item, dict) for item in tasks):
            raise ValueError("--tasks must be a JSON array of objects (or path to a JSON file containing one).")
    except Exception as exc:
        return _cul_emit_error("pool", exc, as_json)

    try:
        raise RuntimeError("Legacy pool batch runner was removed in v3; use `fractalpus.cul_pool`.")
    except Exception as exc:
        return _cul_emit_error("pool", exc, as_json)


def cmd_cul_dispatch(args: argparse.Namespace) -> int:
    ctx = _cul_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        from fractalpus.cul.element_store import ElementStore
        from fractalpus.cul.hybrid_dispatch import (
            DEFAULT_CDP_URL,
            HybridDispatcher,
            build_live_cdp_backend,
            load_fixture_dispatcher,
        )
    except Exception as exc:
        return _cul_emit_error("dispatch", exc, as_json)

    store = None
    try:
        if args.fixture:
            dispatcher, _fixture = load_fixture_dispatcher(Path(str(args.fixture)))
        else:
            store = ElementStore(args.db) if args.db else None
            cdp_url = str(
                getattr(args, "cdp_url", None)
                or os.environ.get("FRACTALPUS_CDP_URL")
                or DEFAULT_CDP_URL
            ).strip()
            cdp_manager, cdp_invoker = build_live_cdp_backend(cdp_url, origin=str(args.origin))
            dispatcher = HybridDispatcher(
                element_store=store,
                cdp_manager=cdp_manager,
                cdp_invoker=cdp_invoker,
                native_bridge=None,
            )

        receipt = dispatcher.dispatch(
            tab=str(args.tab),
            target=str(args.target),
            origin=str(args.origin),
            force_vision=bool(args.force_vision),
            occluded=bool(args.occluded),
            canvas=bool(args.canvas),
            unlabelled=bool(args.unlabelled),
        )
    except Exception as exc:
        return _cul_emit_error("dispatch", exc, as_json)
    finally:
        if store is not None:
            store.close()

    payload = receipt.to_dict()
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"dispatch tab={receipt.tab} target={receipt.target} "
            f"route={receipt.route_taken} ok={receipt.ok} "
            f"focus_theft={receipt.focus_theft_events} "
            f"vlm_reduction_pct={receipt.vlm_token_reduction_pct}"
        )
    return 0 if receipt.ok else 1


def cmd_cul_hunt(args: argparse.Namespace) -> int:
    ctx = _cul_load_context(args)
    as_json = bool(ctx.get("as_json", False))
    try:
        raise RuntimeError("Legacy visual hunt engine was removed in v3; use `fractalpus cul validate-trace`.")
    except Exception as exc:
        return _cul_emit_error("hunt", exc, as_json)


def cmd_cul_counterfactual(args: argparse.Namespace) -> int:
    try:
        from fractalpus.cul.counterfactual_harness import main as counterfactual_main
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    argv: list[str] = ["--mode", str(args.mode)]
    if args.rubric_path:
        argv.extend(["--rubric-path", str(args.rubric_path)])
    if args.output:
        argv.extend(["--output", str(args.output)])
    if not bool(args.headless):
        argv.append("--no-headless")
    return int(counterfactual_main(argv))


def cmd_cul_ab_diff(args: argparse.Namespace) -> int:
    try:
        from fractalpus.cul.ab_diff_runner import main as ab_diff_main
    except Exception as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    argv: list[str] = [
        "--baseline-url",
        str(args.baseline_url),
        "--candidate-url",
        str(args.candidate_url),
    ]
    if args.assertions_path:
        argv.extend(["--assertions-path", str(args.assertions_path)])
    if args.journey_path:
        argv.extend(["--journey-path", str(args.journey_path)])
    if args.output:
        argv.extend(["--output", str(args.output)])
    if not bool(args.headless):
        argv.append("--no-headless")
    if bool(getattr(args, "json", False)):
        argv.append("--json")
    return int(ab_diff_main(argv))


def cmd_dogfood_run(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    repo_root = (
        Path(args.repo_root).expanduser().resolve()
        if args.repo_root
        else _cul_discover_repo_root(Path.cwd().resolve())
    )
    ops_dir = Path(args.ops_dir).expanduser().resolve() if args.ops_dir else (repo_root / ".ops" / "dogfood")
    try:
        from fractalpus.self_host_dogfood import run_self_host_dogfood_cycle

        report = run_self_host_dogfood_cycle(
            repo_root=repo_root,
            ops_dir=ops_dir,
            live_mode=not bool(args.unit_only),
        )
        payload = report.to_dict()
        if args.json_out:
            out_path = Path(args.json_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(
                out_path,
                json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
            )
    except Exception as exc:
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "command": "dogfood run",
                        "error_type": exc.__class__.__name__,
                        "error": str(exc),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            sys.stderr.write(f"error (dogfood run): {exc.__class__.__name__}: {exc}\n")
        return 1

    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        mb = payload.get("measured_benefit") if isinstance(payload.get("measured_benefit"), dict) else {}
        print(
            f"dogfood overall_status={payload.get('overall_status', '?')} "
            f"stages={mb.get('stages_ok', '?')}/{mb.get('stages_total', '?')} "
            f"unit_verified={payload.get('unit_verified', '?')} "
            f"live_verified={payload.get('live_verified', '?')} "
            f"ops_dir={ops_dir}"
        )
    return 0 if payload.get("overall_status") != "error" else 1


def cmd_script(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "script_command", "")
    rest = list(getattr(args, "script_args", []) or [])
    if subcmd == "heal":
        from fractalpus.smartscripts import healer as _healer

        if hasattr(_healer, "main"):
            return int(_healer.main(rest))
        print(f"smartscripts.healer loaded (symbols: {len(dir(_healer))})")
        return 0
    if "--skill-compiler" in rest:
        from fractalpus.smartscripts._primitives import SkillCompiler, SkillExecutor

        compiler = SkillCompiler()
        executor = SkillExecutor()
        print(f"smartscripts ready compiler={type(compiler).__name__} executor={type(executor).__name__}")
        return 0
    from fractalpus.smartscripts import __main__ as _smartscripts_mod

    return _invoke_module_main_with_prog(_smartscripts_mod, _smartscripts_mod.main, [subcmd, *rest], prog_label="fractalpus script")


def cmd_profile(args: argparse.Namespace) -> int:
    from fractalpus.cognitive_profiler import CognitiveProfiler, CognitiveTraceLedger, summarize_traces

    ledger_path = Path(args.ledger) if getattr(args, "ledger", None) else Path(".ops/cognitive_traces.jsonl")
    ledger = CognitiveTraceLedger(ledger_path)
    profiler = CognitiveProfiler(ledger=ledger)
    records = ledger.read_all() if hasattr(ledger, "read_all") and ledger_path.exists() else []
    summary = summarize_traces(records)
    payload = {
        "ledger_path": str(ledger_path),
        "record_count": len(records),
        "signatures": len(summary),
        "profiler": type(profiler).__name__,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"profile ledger={ledger_path} records={len(records)} signatures={len(summary)}")
    return 0


def cmd_jit(args: argparse.Namespace) -> int:
    from fractalpus.smartscripts._primitives import run_stack_descent_ablation

    trials = max(1, int(getattr(args, "trials", 5)))
    report = run_stack_descent_ablation(trials=trials)
    payload = report.to_dict() if hasattr(report, "to_dict") else vars(report)
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(f"jit ablation trials={trials} ok={payload.get('ok', True)}")
    return 0


def cmd_blackboard(args: argparse.Namespace) -> int:
    from fractalpus.blackboard_g1 import CausalGraveyard, StigmergicBlackboard

    state_dir = Path(getattr(args, "state_dir", None) or ".ops/blackboard")
    board = StigmergicBlackboard(state_dir / "board.json")
    graveyard = CausalGraveyard(state_dir / "graveyard.json")
    payload = {
        "state_dir": str(state_dir),
        "board_entries": len(board.entries()) if hasattr(board, "entries") else 0,
        "graveyard_scars": len(graveyard.scars()) if hasattr(graveyard, "scars") else 0,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"blackboard state_dir={state_dir} "
            f"entries={payload['board_entries']} scars={payload['graveyard_scars']}"
        )
    return 0


def cmd_tablets(args: argparse.Namespace) -> int:
    from fractalpus.federated_tablets import FederatedRegistry

    reg_dir = Path(getattr(args, "registry_dir", None) or ".ops/tablets")
    registry = FederatedRegistry(reg_dir)
    bundles = registry.list_bundles() if hasattr(registry, "list_bundles") else []
    payload = {"registry_dir": str(reg_dir), "bundle_count": len(bundles)}
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"tablets registry_dir={reg_dir} bundles={len(bundles)}")
    return 0


def cmd_wire(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "wire_command", "protocol")
    rest = list(getattr(args, "wire_args", []) or [])
    if subcmd == "bridge":
        from fractalpus.wire_fleet_bridge import main as _bridge_main

        return int(_bridge_main(rest))
    from fractalpus.wire_protocol import main as _proto_main

    return int(_proto_main(rest))


def _team_resolve_repo_root(args: argparse.Namespace) -> Path:
    return Path(getattr(args, "repo", None) or ".").resolve()


def _team_resolve_handle(args: argparse.Namespace, repo_root: Path, error_cls: type[Exception]) -> str:
    explicit = getattr(args, "handle", None)
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    try:
        import config_loader  # type: ignore[import-not-found]
    except ImportError:
        from scripts import config_loader  # type: ignore[no-redef]
    cfg = config_loader.load_local_team_config(repo_root)
    handle = str(cfg.get("handle") or "").strip() if isinstance(cfg, dict) else ""
    if not handle:
        raise error_cls("No GitHub handle configured. Run `fractalpus team join --handle <gh_handle>` or pass --handle.")
    return handle


def _team_resolve_github_repo(args: argparse.Namespace, repo_root: Path, error_cls: type[Exception]) -> str:
    explicit = getattr(args, "github_repo", None)
    if explicit and str(explicit).strip():
        return str(explicit).strip()
    try:
        import config_loader  # type: ignore[import-not-found]
    except ImportError:
        from scripts import config_loader  # type: ignore[no-redef]
    repo = config_loader.resolve_github_repo(repo_root) if hasattr(config_loader, "resolve_github_repo") else ""
    if not repo:
        try:
            import gh_board  # type: ignore[import-not-found]
        except ImportError:
            from scripts import gh_board  # type: ignore[no-redef]
        if hasattr(gh_board, "resolve_repo"):
            try:
                repo = str(gh_board.resolve_repo(cwd=repo_root) or "").strip()
            except Exception:
                repo = ""
    if not repo:
        raise error_cls("Could not resolve GitHub repository (owner/repo). Pass --github-repo or configure github.repo.")
    return repo


def _team_emit(args: argparse.Namespace, payload: dict[str, Any], text_line: str) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(text_line)


def cmd_team(args: argparse.Namespace) -> int:
    _team_mod = _import_fractalpus_module("team_coswarm")
    DEFAULT_LEASE_TTL_SECONDS = _team_mod.DEFAULT_LEASE_TTL_SECONDS
    GitHubLeaseStore = _team_mod.GitHubLeaseStore
    LeaseConflictError = _team_mod.LeaseConflictError
    TeamCoswarmError = _team_mod.TeamCoswarmError
    TeamSecurityError = _team_mod.TeamSecurityError
    acquire_lease = _team_mod.acquire_lease
    compute_team_branch = _team_mod.compute_team_branch
    join_team = _team_mod.join_team
    lease_status = _team_mod.lease_status
    parse_ttl_seconds = _team_mod.parse_ttl_seconds
    release_lease = _team_mod.release_lease
    renew_lease = _team_mod.renew_lease

    subcmd = str(getattr(args, "team_command", "") or "").strip()
    repo_root = _team_resolve_repo_root(args)
    try:
        if subcmd == "join":
            res = join_team(args.handle, repo_root)
            _team_emit(
                args,
                {"ok": True, "command": "team join", **res},
                f"team join handle={res.get('handle')} branch_prefix={res.get('branch_prefix')}",
            )
            return 0

        if subcmd == "lease":
            globs = [g.strip() for g in (getattr(args, "glob", None) or []) if g and g.strip()]
            if getattr(args, "globs", None):
                globs.extend(g.strip() for g in str(args.globs).split(",") if g.strip())
            if not globs:
                raise TeamCoswarmError("At least one --glob or --globs pattern is required.")
            ttl_raw = getattr(args, "ttl", None)
            ttl_seconds = parse_ttl_seconds(ttl_raw) if ttl_raw is not None else DEFAULT_LEASE_TTL_SECONDS
            handle = _team_resolve_handle(args, repo_root, TeamCoswarmError)
            gh_repo = _team_resolve_github_repo(args, repo_root, TeamCoswarmError)
            store = GitHubLeaseStore(gh_repo)
            rec = acquire_lease(store, issue=args.issue, holder=handle, globs=globs, ttl_seconds=ttl_seconds)
            _team_emit(
                args,
                {"ok": True, "command": "team lease", "lease": rec.to_dict()},
                f"team lease issue=#{rec.issue} holder={rec.holder} fencing_token={rec.fencing_token}",
            )
            return 0

        if subcmd == "renew":
            ttl_raw = getattr(args, "ttl", None)
            ttl_seconds = parse_ttl_seconds(ttl_raw) if ttl_raw is not None else DEFAULT_LEASE_TTL_SECONDS
            handle = _team_resolve_handle(args, repo_root, TeamCoswarmError)
            gh_repo = _team_resolve_github_repo(args, repo_root, TeamCoswarmError)
            store = GitHubLeaseStore(gh_repo)
            rec = renew_lease(
                store,
                issue=args.issue,
                holder=handle,
                ttl_seconds=ttl_seconds,
                fencing_token=getattr(args, "fencing_token", None),
            )
            _team_emit(
                args,
                {"ok": True, "command": "team renew", "lease": rec.to_dict()},
                f"team renew issue=#{rec.issue} holder={rec.holder} expires={rec.expires_utc}",
            )
            return 0

        if subcmd == "release":
            handle = _team_resolve_handle(args, repo_root, TeamCoswarmError)
            gh_repo = _team_resolve_github_repo(args, repo_root, TeamCoswarmError)
            store = GitHubLeaseStore(gh_repo)
            released = release_lease(
                store,
                issue=args.issue,
                holder=handle,
                fencing_token=getattr(args, "fencing_token", None),
            )
            _team_emit(
                args,
                {"ok": True, "command": "team release", "issue": args.issue, "holder": handle, "released": bool(released)},
                f"team release issue=#{args.issue} holder={handle} released={bool(released)}",
            )
            return 0

        if subcmd == "status":
            gh_repo = _team_resolve_github_repo(args, repo_root, TeamCoswarmError)
            store = GitHubLeaseStore(gh_repo)
            records = lease_status(
                store,
                issue=getattr(args, "issue", None),
                holder=getattr(args, "handle", None),
                include_expired=bool(getattr(args, "include_expired", False)),
            )
            _team_emit(
                args,
                {"ok": True, "command": "team status", "leases": [r.to_dict() for r in records]},
                f"team status leases={len(records)}",
            )
            return 0

        if subcmd == "branch":
            branch_name = compute_team_branch(
                args.slug,
                handle=getattr(args, "handle", None),
                repo_root=repo_root,
            )
            _team_emit(
                args,
                {"ok": True, "command": "team branch", "branch": branch_name},
                branch_name,
            )
            return 0

        raise TeamCoswarmError(f"Unknown team subcommand: {subcmd!r}")
    except LeaseConflictError as exc:
        conflicts = [c.to_dict() if hasattr(c, "to_dict") else vars(c) for c in (getattr(exc, "conflicts", None) or [])]
        _team_emit(
            args,
            {
                "ok": False,
                "command": f"team {subcmd}",
                "error_type": type(exc).__name__,
                "error": str(exc),
                "conflicts": conflicts,
            },
            f"error: {exc}",
        )
        return 2
    except TeamSecurityError as exc:
        _team_emit(
            args,
            {
                "ok": False,
                "command": f"team {subcmd}",
                "error_type": type(exc).__name__,
                "error": str(exc),
                "conflicts": [],
            },
            f"error: {exc}",
        )
        return 2
    except Exception as exc:
        _team_emit(
            args,
            {
                "ok": False,
                "command": f"team {subcmd}",
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            f"error: {exc}",
        )
        return 1


def cmd_contribute(args: argparse.Namespace) -> int:
    subcmd = str(getattr(args, "contribute_command", "") or "").strip()
    claim_shortcut = getattr(args, "claim_issue", None)
    if not subcmd and claim_shortcut:
        subcmd = "claim"

    if not subcmd:
        print(
            "usage: fractalpus contribute [--claim ISSUE_ID] {claim,status,verify-pr,reputation,gate} ...",
            file=sys.stderr,
        )
        return 2

    _ce = _import_fractalpus_module("contributor_economy")

    as_json = bool(getattr(args, "json", False))

    def _emit(payload: dict[str, Any], text_line: str) -> None:
        if as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(text_line)

    try:
        if subcmd == "claim":
            issue_id = claim_shortcut or getattr(args, "issue_id", None) or getattr(args, "issue", None)
            if not issue_id:
                raise ValueError("Issue ID is required (positional <issue_id>, --issue, or --claim).")
            globs = [g.strip() for g in str(getattr(args, "globs", None) or "").split(",") if g.strip()]
            res = _ce.claim_issue(
                issue_id=str(issue_id),
                handle=getattr(args, "handle", None),
                allowed_globs=globs or None,
                ttl=getattr(args, "ttl", None),
                ledger_path=getattr(args, "ledger", None),
            )
            _emit(
                {"ok": True, "command": "contribute claim", **res},
                f"contribute claim issue={res.get('issue_id', issue_id)} handle={res.get('handle')}",
            )
            return 0

        if subcmd == "status":
            res = _ce.get_status(
                issue_id=getattr(args, "issue", None),
                handle=getattr(args, "handle", None),
                ledger_path=getattr(args, "ledger", None),
            )
            _emit(
                {"ok": True, "command": "contribute status", **res},
                f"contribute status claims={len(res.get('claims', []))}",
            )
            return 0

        if subcmd == "verify-pr":
            diff_files = [f.strip() for f in str(getattr(args, "diff_files", None) or "").split(",") if f.strip()]
            res = _ce.verify_pr(
                diff_files=diff_files or None,
                handle=getattr(args, "handle", None),
                diff_file=getattr(args, "diff_file", None),
                ledger_path=getattr(args, "ledger", None),
            )
            ok = bool(res.get("ok", True))
            _emit(
                {"ok": ok, "command": "contribute verify-pr", **res},
                f"contribute verify-pr ok={ok}",
            )
            return 0 if ok else 1

        if subcmd == "reputation":
            res = _ce.get_reputation(
                handle=getattr(args, "handle", None),
                ledger_path=getattr(args, "ledger", None),
            )
            _emit(
                {"ok": True, "command": "contribute reputation", **res},
                f"contribute reputation handle={res.get('handle')} score={res.get('score')}",
            )
            return 0

        if subcmd == "gate":
            diff_files = [f.strip() for f in str(getattr(args, "diff_files", None) or "").split(",") if f.strip()]
            res = _ce.run_gate(
                diff_files=diff_files or None,
                handle=getattr(args, "handle", None),
                diff_file=getattr(args, "diff_file", None),
                ledger_path=getattr(args, "ledger", None),
                no_borax=bool(getattr(args, "no_borax", False)),
            )
            ok = bool(res.get("ok", True))
            _emit(
                {"ok": ok, "command": "contribute gate", **res},
                f"contribute gate ok={ok}",
            )
            return 0 if ok else 1

        raise ValueError(f"Unknown contribute subcommand: {subcmd}")
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "command": f"contribute {subcmd}", "error": str(exc)}, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1


_PROTECTED_MEGA_EPICS: frozenset[int] = frozenset(
    {313, 314, 316, 317, 318, 345, 346, 355, 356, 359, 360, 361, 365, 368, 617, 296}
)


def cmd_ship(args: argparse.Namespace) -> int:
    """Idempotent PR ship: conflict pre-check, check verification, squash merge, protected issue close, ff-only pull, worktree cleanup, and SHA receipt."""
    pr_ref = str(getattr(args, "pr", "")).lstrip("#").strip()
    base = str(getattr(args, "base", "main") or "main").strip()
    repo_slug = getattr(args, "repo", None)
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))
    allow_offline = bool(getattr(args, "allow_offline_checks", False))
    check_receipt_path = getattr(args, "check_receipt", None)
    close_issues: list[int] = list(getattr(args, "close_issue", None) or [])
    worktree_path = getattr(args, "worktree", None)
    post_sha_issue = getattr(args, "post_sha_issue", None)

    receipt: dict[str, Any] = {
        "ok": False,
        "pr": pr_ref,
        "base": base,
        "dry_run": dry_run,
        "merge_sha": None,
        "closed_issues": [],
        "skipped_protected_issues": [],
        "warnings": [],
        "steps": {},
    }

    def _finish(code: int) -> int:
        receipt["ok"] = code == 0
        if as_json:
            print(json.dumps(receipt, indent=2))
        else:
            status = "OK" if code == 0 else "FAIL"
            print(f"ship #{pr_ref} ({status}) dry_run={dry_run} sha={receipt.get('merge_sha')}")
            for w in receipt["warnings"]:
                print(f"warn: {w}", file=sys.stderr)
        return code

    # 1. git merge-tree conflict pre-check
    mt_proc = subprocess.run(
        ["git", "merge-tree", "--write-tree", "HEAD", f"origin/{base}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if mt_proc.returncode != 0:
        receipt["steps"]["merge_tree"] = {"ok": False, "stderr": mt_proc.stderr.strip(), "stdout": mt_proc.stdout.strip()}
        receipt["error"] = f"git merge-tree conflict pre-check failed against origin/{base}"
        return _finish(1)
    receipt["steps"]["merge_tree"] = {"ok": True}

    # 2. Check-status verification via gh pr view
    gh_repo_args = ["--repo", str(repo_slug)] if repo_slug else []
    pr_view_cmd = [
        "gh", "pr", "view", pr_ref,
        *gh_repo_args,
        "--json", "statusCheckRollup,state,mergeable,headRefName,headRefOid",
    ]
    pr_proc = subprocess.run(pr_view_cmd, capture_output=True, text=True, check=False)
    checks_ok = False
    if pr_proc.returncode == 0:
        try:
            pr_data = json.loads(pr_proc.stdout or "{}")
            receipt["merge_sha"] = pr_data.get("headRefOid")
            rollup = pr_data.get("statusCheckRollup") or []
            bad = [
                c for c in rollup
                if str(c.get("conclusion") or "").upper() not in ("", "SUCCESS", "NEUTRAL", "SKIPPED")
                or str(c.get("status") or "").upper() not in ("", "COMPLETED")
            ]
            if not bad and str(pr_data.get("mergeable") or "").upper() != "CONFLICTING":
                checks_ok = True
            receipt["steps"]["pr_view"] = {"ok": checks_ok, "state": pr_data.get("state"), "mergeable": pr_data.get("mergeable")}
        except Exception as exc:
            receipt["steps"]["pr_view"] = {"ok": False, "error": str(exc)}
    else:
        receipt["steps"]["pr_view"] = {"ok": False, "stderr": pr_proc.stderr.strip()}

    if not checks_ok:
        if allow_offline and check_receipt_path and Path(check_receipt_path).is_file():
            try:
                _ = json.loads(Path(check_receipt_path).read_text(encoding="utf-8"))
                checks_ok = True
                receipt["warnings"].append(f"offline check receipt accepted from {check_receipt_path}")
            except Exception as exc:
                receipt["error"] = f"invalid offline check receipt {check_receipt_path}: {exc}"
                return _finish(1)
        else:
            receipt["error"] = f"PR #{pr_ref} checks/mergeability verification failed"
            return _finish(1)

    # 3. gh pr merge <pr> --squash --delete-branch
    if dry_run:
        receipt["steps"]["merge"] = {"ok": True, "skipped": "dry_run"}
    else:
        merge_cmd = ["gh", "pr", "merge", pr_ref, *gh_repo_args, "--squash", "--delete-branch"]
        m_proc = subprocess.run(merge_cmd, capture_output=True, text=True, check=False)
        if m_proc.returncode != 0:
            receipt["steps"]["merge"] = {"ok": False, "stderr": m_proc.stderr.strip()}
            receipt["error"] = f"gh pr merge #{pr_ref} failed"
            return _finish(1)
        receipt["steps"]["merge"] = {"ok": True}

    # 4. Optional --close-issue <N> with HARD Mega-Epic protection
    for issue_num in close_issues:
        is_protected = issue_num in _PROTECTED_MEGA_EPICS
        if not is_protected:
            iv_proc = subprocess.run(
                ["gh", "issue", "view", str(issue_num), *gh_repo_args, "--json", "labels"],
                capture_output=True,
                text=True,
                check=False,
            )
            if iv_proc.returncode == 0:
                try:
                    labels = [str(lb.get("name") or "") for lb in (json.loads(iv_proc.stdout or "{}").get("labels") or [])]
                    if "type:mega-epic" in labels:
                        is_protected = True
                except Exception:
                    pass
        if is_protected:
            receipt["skipped_protected_issues"].append(issue_num)
            receipt["warnings"].append(f"refused to close protected Mega-Epic #{issue_num}")
            continue
        if not dry_run:
            c_proc = subprocess.run(
                ["gh", "issue", "close", str(issue_num), *gh_repo_args],
                capture_output=True,
                text=True,
                check=False,
            )
            if c_proc.returncode == 0:
                receipt["closed_issues"].append(issue_num)
            else:
                receipt["warnings"].append(f"failed to close issue #{issue_num}: {c_proc.stderr.strip()}")
        else:
            receipt["closed_issues"].append(issue_num)

    # 5. git pull --ff-only origin <base> if current checkout is on <base>
    if not dry_run:
        br_proc = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, check=False)
        if br_proc.returncode == 0 and br_proc.stdout.strip() == base:
            pull_proc = subprocess.run(["git", "pull", "--ff-only", "origin", base], capture_output=True, text=True, check=False)
            receipt["steps"]["pull"] = {"ok": pull_proc.returncode == 0, "stderr": pull_proc.stderr.strip()}

    # 6. Optional --worktree <path> Windows-safe cleanup
    if worktree_path:
        try:
            wt_mod = _load_script_module("worktree_gc")
            remove_fn = getattr(wt_mod, "remove_worktree_safe", None) if wt_mod is not None else None
            if not callable(remove_fn):
                raise ImportError("worktree_gc.remove_worktree_safe unavailable")
            wt_res = remove_fn(worktree_path, dry_run=dry_run)
            receipt["steps"]["worktree_cleanup"] = {"ok": True, "result": wt_res}
        except Exception as exc:
            receipt["warnings"].append(f"worktree cleanup skipped/failed: {exc}")
            receipt["steps"]["worktree_cleanup"] = {"ok": False, "error": str(exc)}

    # 7. Optional --post-sha-issue <N>
    if post_sha_issue is not None:
        sha_str = receipt.get("merge_sha") or "unknown"
        body = f"Shipped PR #{pr_ref} -> `{base}` (SHA: `{sha_str}`)."
        if not dry_run:
            p_proc = subprocess.run(
                ["gh", "issue", "comment", str(post_sha_issue), *gh_repo_args, "--body", body],
                capture_output=True,
                text=True,
                check=False,
            )
            receipt["steps"]["post_sha_issue"] = {"ok": p_proc.returncode == 0}
        else:
            receipt["steps"]["post_sha_issue"] = {"ok": True, "skipped": "dry_run"}

    return _finish(0)


def cmd_worktree_gc(args: argparse.Namespace) -> int:
    """Garbage-collect git worktrees safely via scripts/worktree_gc.py."""
    as_json = bool(getattr(args, "json", False))
    try:
        wt_mod = _load_script_module("worktree_gc")
        gc_fn = getattr(wt_mod, "gc_worktrees", None) if wt_mod is not None else None
        if not callable(gc_fn):
            raise ImportError("scripts/worktree_gc.py (gc_worktrees) is unavailable")
        res = gc_fn(
            repo_root=getattr(args, "repo", ".") or ".",
            worktree_root=getattr(args, "worktree_root", None),
            merged_only=not bool(getattr(args, "all", False)),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        if as_json:
            print(json.dumps(res, indent=2, default=str))
        else:
            print(f"worktree gc completed: {res}")
        return 0
    except Exception as exc:
        err = {"ok": False, "error": str(exc)}
        if as_json:
            print(json.dumps(err, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_onboard(args: argparse.Namespace) -> int:
    """Onboard a repository via scripts/quick_onboard.py."""
    as_json = bool(getattr(args, "json", False))
    try:
        mod = _load_script_module("quick_onboard")
        fn = getattr(mod, "quick_onboard_repo", None) if mod is not None else None
        if not callable(fn):
            raise ImportError("scripts/quick_onboard.py (quick_onboard_repo) is unavailable")
        res = fn(
            getattr(args, "repo", ".") or ".",
            airgap=bool(getattr(args, "airgap", False)),
            target_schema=str(getattr(args, "target_schema", "2.0") or "2.0"),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        if as_json:
            print(json.dumps(res, indent=2, default=str))
        else:
            print(f"onboard completed: {res.get('repo_root', getattr(args, 'repo', '.'))}")
        return 0
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


def cmd_benchmark(args: argparse.Namespace) -> int:
    """Run closed-loop org benchmark or fault-injection suite."""
    as_json = bool(getattr(args, "json", False))
    try:
        from scripts.closed_loop_org_benchmark import (
            run_closed_loop_org_benchmark,
            run_fault_injection_suite,
        )

        if getattr(args, "fault_injection", False):
            res = run_fault_injection_suite()
        else:
            report = run_closed_loop_org_benchmark(waves=int(getattr(args, "waves", 3) or 3))
            if hasattr(report, "to_dict"):
                res = report.to_dict()
            else:
                import dataclasses
                res = dataclasses.asdict(report) if dataclasses.is_dataclass(report) else {"report": str(report)}
        if as_json:
            print(json.dumps(res, indent=2, default=str))
        else:
            print(json.dumps(res, indent=2, default=str))
        return 0
    except Exception as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fractalpus",
        description="Universal multi-level agent org OS & single-file model-tier CLI.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {get_plugin_version()}",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _cell_registered_cmds: set[str] = set()
    try:
        from fractalpus.commands import register_all_commands as _register_cell_commands
        _cell_registered_cmds = _register_cell_commands(sub)
    except ImportError:
        _cell_registered_cmds = set()

    # init
    p_init = sub.add_parser("init", help="Adapt a repository with .ops/, AGENTS.md, and optional .codex/ hooks.")
    p_init.add_argument(
        "repo_dir",
        nargs="?",
        default=".",
        help="Target repository directory (defaults to current directory).",
    )
    p_init.add_argument("--project", help="Human-readable project name (defaults to directory name).")
    p_init.add_argument("--mission", help="Initial mission summary.")
    p_init.add_argument("--github-repo", dest="github_repo", help="Override github.repo (owner/repo) in .ops/fractalpus.json.")
    p_init.add_argument("--worktree-root", dest="worktree_root", help="Write machine-local paths.worktree_root into .ops/fractalpus.local.json.")
    p_init.add_argument("--ops-runtime-dir", dest="ops_runtime_dir", help="Write machine-local paths.ops_runtime_dir into .ops/fractalpus.local.json.")
    p_init.add_argument("--interactive", action="store_true", help="Run interactive setup prompts (EOF falls back to defaults).")
    p_init.add_argument("--auto", action="store_true", help="Auto-profile the repo and tailor .ops/pcp/project.md, AGENTS.md rules, and .ops/fractalpus.json.")
    p_init.add_argument("--preset", help="Optional preset name from examples/ to apply to .ops/fractalpus.json.")
    p_init.add_argument("--airgap", action="store_true", help="Configure airgap privacy mode, default-off tablet export, Helium eco gear, and repo-isolated .ops/ paths.")
    p_init.add_argument("--codex-hooks", action="store_true", help="Also stamp .codex/hooks.json and .codex/run_hook.py.")
    p_init.add_argument("--bootstrap-main", dest="bootstrap_main", action="store_true", help="If inside a git repo with unborn HEAD (0 commits), create an initial empty baseline commit.")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing stamped files.")
    p_init.set_defaults(func=cmd_init)

    # ci-local
    p_ci_local = sub.add_parser("ci-local", help="Run local CI checks.")
    p_ci_local.add_argument("ci_local_args", nargs=argparse.REMAINDER, help="Arguments forwarded to fractalpus.ci_local.")
    p_ci_local.set_defaults(func=cmd_ci_local)

    # oss-shield
    p_oss_shield = sub.add_parser("oss-shield", help="Run OSS leakage shield check.")
    p_oss_shield.add_argument("oss_shield_args", nargs=argparse.REMAINDER, help="Arguments forwarded to oss_shield_check.")
    p_oss_shield.set_defaults(func=cmd_oss_shield)

    # install
    p_install = sub.add_parser("install", help="Link (symlink/NTFS junction) or copy Fractalpus into the Antigravity plugins directory.")
    p_install.add_argument("--target", help="Override target plugin directory.")
    p_install.add_argument(
        "--mode",
        choices=("link", "junction", "symlink", "copy"),
        default="link",
        help="Install mode: link (default; symlink -> Windows junction -> copy), junction, symlink, or copy.",
    )
    p_install.add_argument("--force", action="store_true", help="Replace existing target directory/link.")
    p_install.set_defaults(func=cmd_install)

    # status
    if "status" not in _cell_registered_cmds:
        p_status = sub.add_parser("status", help="Inspect plugin version, install mode/target, repo schema, and legacy conflicts.")
        p_status.add_argument("--repo", help="Repository directory to inspect (defaults to cwd).")
        p_status.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
        p_status.add_argument("--json", action="store_true", help="Output JSON.")
        p_status.set_defaults(func=cmd_status)

    # upgrade
    if "upgrade" not in _cell_registered_cmds:
        p_upgrade = sub.add_parser("upgrade", help="Refresh plugin install and run idempotent .ops/ and AGENTS.md migrations.")
        p_upgrade.add_argument("--repo", help="Repository directory to upgrade (defaults to cwd).")
        p_upgrade.add_argument("--all-repos", action="store_true", help="Upgrade all repositories registered in the fleet registry.")
        p_upgrade.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files or plugin install.")
        p_upgrade.add_argument("--migrate-legacy", action="store_true", help="Merge missing keys from .ops/ORG_CONFIG.json and archive it.")
        p_upgrade.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
        p_upgrade.add_argument(
            "--from-github",
            action="store_true",
            help="Fetch and install the latest wheel/source from GitHub, refresh plugin install, write lockfile, and run doctor.",
        )
        p_upgrade.add_argument(
            "--auto-upgrade",
            action="store_true",
            help="Non-interactive downstream pull alias for --from-github.",
        )
        p_upgrade.add_argument(
            "--ref",
            default="main",
            help="Git branch, tag, or commit SHA to install with --from-github (default: main).",
        )
        p_upgrade.add_argument(
            "--mode",
            choices=("link", "junction", "symlink", "copy"),
            default=None,
            help="Plugin install mode when installing/refreshing (default: link, or copy for wheel _plugin_root).",
        )
        p_upgrade.add_argument(
            "--force",
            action="store_true",
            help="Force pip reinstall (--force-reinstall --no-deps) during --from-github even if commit SHA is unchanged.",
        )
        p_upgrade.add_argument(
            "--check",
            action="store_true",
            help="Read-only check comparing installed version against the latest GitHub Release.",
        )
        p_upgrade.add_argument(
            "--latest",
            action="store_true",
            help="Resolve the latest GitHub Release tag dynamically and upgrade to it (refuses silent downgrades unless --allow-downgrade is passed).",
        )
        p_upgrade.add_argument(
            "--allow-downgrade",
            action="store_true",
            help="Allow `upgrade --latest` to install a release older than the currently installed version.",
        )
        p_upgrade.add_argument("--json", action="store_true", help="Output JSON.")
        p_upgrade.set_defaults(func=cmd_upgrade)

    # fleet
    p_fleet = sub.add_parser("fleet", help="Manage the multi-repo fleet registry.")
    fleet_sub = p_fleet.add_subparsers(dest="fleet_command", required=True)

    p_f_list = fleet_sub.add_parser("list", help="List registered repositories.")
    p_f_list.add_argument("--all", action="store_true", help="Show all missing/stale entries without truncation.")
    p_f_list.add_argument("--json", action="store_true", help="Output JSON.")
    p_f_list.set_defaults(func=cmd_fleet_list)

    p_f_add = fleet_sub.add_parser("add", help="Register a repository directory in the fleet registry.")
    p_f_add.add_argument("repo_dir", help="Repository directory path.")
    p_f_add.add_argument("--name", help="Optional custom display name (defaults to directory basename).")
    p_f_add.add_argument("--json", action="store_true", help="Output JSON.")
    p_f_add.set_defaults(func=cmd_fleet_add)

    p_f_remove = fleet_sub.add_parser("remove", help="Remove a repository from the fleet registry by path or name.")
    p_f_remove.add_argument("target", help="Repository path or registered name.")
    p_f_remove.add_argument("--json", action="store_true", help="Output JSON.")
    p_f_remove.set_defaults(func=cmd_fleet_remove)

    # models
    p_models = sub.add_parser("models", help="Inspect or update model tiers in one command.")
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

    # preset
    p_preset = sub.add_parser("preset", help="List or apply a config preset from examples/.")
    p_preset.add_argument("name", nargs="?", help="Preset name (e.g. balanced, frontier-heavy, budget-fast).")
    p_preset.add_argument("--list", action="store_true", help="List available presets.")
    p_preset.add_argument("--repo", help="Target repository directory.")
    p_preset.add_argument("--config", help="Explicit target config JSON path.")
    p_preset.set_defaults(func=cmd_preset)

    # gear
    p_gear = sub.add_parser("gear", help="Inspect or set automatic transmission gears (eco/cruise/high/overdrive).")
    gear_sub = p_gear.add_subparsers(dest="gear_command", required=True)

    p_g_show = gear_sub.add_parser("show", help="Show effective gear, envelope, and safe model buckets.")
    p_g_show.add_argument("--scope", default="org", help="Scope: org, epic:<N>, slot:<name>, or path:<glob>.")
    p_g_show.add_argument("--repo", help="Repository directory to read .ops/fractalpus.json from.")
    p_g_show.add_argument("--config", help="Explicit config JSON path.")
    p_g_show.add_argument("--json", action="store_true", help="Output JSON.")
    p_g_show.set_defaults(func=cmd_gear_show)

    p_g_set = gear_sub.add_parser("set", help="Set transmission gear and/or [min_gear, max_gear] envelope.")
    p_g_set.add_argument("gear", help="Target gear.")
    p_g_set.add_argument("--scope", default="org", help="Scope: org, epic:<N>, slot:<name>, or path:<glob>.")
    p_g_set.add_argument("--min-gear", dest="min_gear", help="Minimum gear bound.")
    p_g_set.add_argument("--max-gear", dest="max_gear", help="Maximum gear bound.")
    p_g_set.add_argument("--override", action="store_true", help="Explicit human override (may expand envelope).")
    p_g_set.add_argument("--repo", help="Repository directory whose .ops/fractalpus.json should be updated.")
    p_g_set.add_argument("--config", help="Explicit target config JSON path.")
    p_g_set.add_argument("--json", action="store_true", help="Output JSON.")
    p_g_set.set_defaults(func=cmd_gear_set)

    # doctor
    if "doctor" not in _cell_registered_cmds:
        p_doctor = sub.add_parser("doctor", help="Validate config, git, gh CLI, hooks, repo state, and advisory vitals.")
        p_doctor.add_argument("--repo", help="Repository directory to check.")
        p_doctor.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
        p_doctor.add_argument("--fix", action="store_true", help="Auto-fix lockfile version drift and orphaned staging dirs.")
        p_doctor.add_argument("--json", action="store_true", help="Output JSON.")
        p_doctor.add_argument("--out", default="", help="Optional output file path (written as UTF-8 without BOM).")
        p_doctor.set_defaults(func=cmd_doctor)

    # capabilities
    p_caps = sub.add_parser("capabilities", help="Report installed/repo versions, stale-checkout status, subsystems, and Windows env.")
    p_caps.add_argument("--repo", default=".", help="Repository directory to inspect (default: .).")
    p_caps.add_argument("--verify-live", dest="verify_live", action="store_true", help="Run live capability probes via fractalpus.live_probes.")
    p_caps.add_argument("--live-network", "--include-network", dest="live_network", action="store_true", help="Include live network capability probes.")
    p_caps.add_argument("--json", action="store_true", help="Output JSON.")
    p_caps.add_argument("--out", default="", help="Optional output file path (written as UTF-8 without BOM).")
    p_caps.set_defaults(func=cmd_capabilities)

    # metrics
    p_metrics = sub.add_parser("metrics", help="Aggregate empirical cross-wave RSI telemetry from ops artifacts.")
    p_metrics.add_argument(
        "--ops-dir",
        dest="ops_dir",
        default="",
        help="Path to the ops runtime directory (defaults to config paths.ops_runtime_dir if configured).",
    )
    metrics_fmt = p_metrics.add_mutually_exclusive_group()
    metrics_fmt.add_argument("--json", action="store_true", help="Emit structured JSON report.")
    metrics_fmt.add_argument("--markdown", action="store_true", help="Emit Markdown summary report (default).")
    p_metrics.add_argument("--out", default="", help="Optional output file path (written atomically).")
    p_metrics.add_argument("--min-samples", dest="min_samples", type=int, default=None, help="Minimum samples forwarded to rsi_metrics.")
    p_metrics.add_argument("--self-test", dest="self_test", action="store_true", help="Run rsi_metrics built-in self-test.")
    p_metrics.add_argument("--routing", action="store_true", help="Show routing_bandit empirical prior ledger summary.")
    p_metrics.add_argument("--ledger", default="", help="Optional path to routing_ledger.jsonl (used with --routing).")
    p_metrics.set_defaults(func=cmd_metrics)

    # top
    p_top = sub.add_parser("top", help="Show human-first live ASCII tree of active agent conversations.")
    p_top.add_argument("--ops-dir", dest="ops_dir", default="", help="Path to ops runtime directory.")
    p_top.add_argument("--manifest", default="", help="Optional explicit MANIFEST_*.json path.")
    p_top.add_argument("--watch", type=float, default=None, help="Refresh interval in seconds (> 0).")
    p_top.add_argument("--all", action="store_true", help="Include retired/completed conversations.")
    p_top.add_argument("--json", action="store_true", help="Emit structured JSON snapshot.")
    p_top.add_argument("--out", default="", help="Optional output file path (written as UTF-8 without BOM).")
    p_top.set_defaults(func=cmd_top)

    # cul
    def _add_cul_common_args(target: argparse.ArgumentParser, *, suppress_defaults: bool, include_path_alias: bool = False) -> None:
        dflt = argparse.SUPPRESS if suppress_defaults else None
        target.add_argument("--repo-root", dest="cul_repo_root", default=dflt, help="Repository root for resolving config and relative paths.")
        target.add_argument("--config", dest="cul_config", default=dflt, help="Explicit config JSON path.")
        target.add_argument("--json", dest="cul_json", action="store_true", default=dflt, help="Output JSON.")
        if include_path_alias:
            target.add_argument("--kill-switch-path", "--path", dest="cul_kill_switch_path", default=dflt, help="Override kill-switch sentinel path.")
        else:
            target.add_argument("--kill-switch-path", dest="cul_kill_switch_path", default=dflt, help="Override kill-switch sentinel path.")
        target.add_argument("--outcomes-log", dest="cul_outcomes_log", default=dflt, help="Override CUL outcomes JSONL log path.")
        target.add_argument("--culd-addr", dest="cul_culd_addr", default=dflt, help="Optional culd daemon loopback address (host:port) for keep-alive probing (env: FRACTALPUS_CULD_ADDR).")

    p_cul = sub.add_parser("cul", help="Desktop/window CUL operator, capture, probe, topology, replay, auth, and kill-switch.")
    _add_cul_common_args(p_cul, suppress_defaults=False)
    cul_sub = p_cul.add_subparsers(dest="cul_command", required=True)

    p_cul_status = cul_sub.add_parser(
        "status",
        help="Query cul_cli backend and kill-switch status.",
        description="Query cul_cli backend and kill-switch status (read-only inspection).",
        epilog=(
            "Exit codes:\n"
            "  0  Healthy / ready (read-only inspection).\n"
            "  1  Backend reported unhealthy state (ok: false, kill_switch_engaged: true,\n"
            "     available: false, ready: false, healthy: false, enabled: false, or non-zero native exit).\n"
            "  2  cul_cli binary not found, exec error/timeout, or policy gate abstention."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_cul_common_args(p_cul_status, suppress_defaults=True)
    p_cul_status.set_defaults(func=cmd_cul_status)

    p_cul_topology = cul_sub.add_parser("topology", help="Inspect CUL window/display topology.")
    _add_cul_common_args(p_cul_topology, suppress_defaults=True)
    p_cul_topology.set_defaults(func=cmd_cul_topology)

    p_cul_capture = cul_sub.add_parser("capture", help="Capture a target window via cul_cli (gated by kill-switch).")
    _add_cul_common_args(p_cul_capture, suppress_defaults=True)
    p_cul_capture.add_argument("--hwnd", default="owned-demo", help="Target window handle or alias (default: owned-demo).")
    p_cul_capture.set_defaults(func=cmd_cul_capture)

    p_cul_probe = cul_sub.add_parser("probe", help="Probe text/UI state via cul_cli.")
    _add_cul_common_args(p_cul_probe, suppress_defaults=True)
    p_cul_probe.add_argument("--text", required=True, help="Probe text query.")
    p_cul_probe.add_argument("--hwnd", default=None, help="Optional target window handle or alias.")
    p_cul_probe.set_defaults(func=cmd_cul_probe)

    p_cul_operator = cul_sub.add_parser("operator", help="Run CUL operator action via cul_cli (gated by kill-switch).")
    _add_cul_common_args(p_cul_operator, suppress_defaults=True)
    p_cul_operator.add_argument("--owned-window-demo", dest="owned_window_demo", action="store_true", help="Run the owned-window demo mode.")
    p_cul_operator.add_argument("--hwnd", default=None, help="Optional target window handle or alias.")
    p_cul_operator.add_argument("extra_args", nargs=argparse.REMAINDER, help="Additional arguments forwarded to cul_cli operator.")
    p_cul_operator.set_defaults(func=cmd_cul_operator)

    p_cul_replay = cul_sub.add_parser("replay", help="Replay and summarize CUL outcomes JSONL telemetry.")
    _add_cul_common_args(p_cul_replay, suppress_defaults=True)
    p_cul_replay.add_argument("--limit", type=int, default=20, help="Number of trailing entries to return (<=0 for all; default: 20).")
    p_cul_replay.set_defaults(func=cmd_cul_replay)

    p_cul_auth = cul_sub.add_parser("auth", help="Report effective CUL authorization policy.")
    _add_cul_common_args(p_cul_auth, suppress_defaults=True)
    p_cul_auth.set_defaults(func=cmd_cul_auth)

    p_cul_ks = cul_sub.add_parser("kill-switch", help="Inspect, engage, or clear the CUL kill-switch sentinel.")
    _add_cul_common_args(p_cul_ks, suppress_defaults=True, include_path_alias=True)
    p_cul_ks.add_argument("action", choices=("status", "engage", "clear"), help="Kill-switch action.")
    p_cul_ks.set_defaults(func=cmd_cul_kill_switch)

    p_cul_visual_qa = cul_sub.add_parser("visual-qa", help="Run CUL visual QA against an HTML file or localhost URL.")
    _add_cul_common_args(p_cul_visual_qa, suppress_defaults=True)
    p_cul_visual_qa.add_argument("--target", required=True, help="HTML file path or localhost URL.")
    p_cul_visual_qa.add_argument("--out", default=None, help="Optional receipt JSON output path.")
    p_cul_visual_qa.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_cul_visual_qa.add_argument("--trace-out", dest="trace_out", default=None, help="Optional trace output path.")
    p_cul_visual_qa.add_argument("--cul-bin", dest="cul_bin", default=None, help="Optional cul_cli binary override.")
    p_cul_visual_qa.add_argument(
        "--vision-mode",
        dest="vision_mode",
        default="jev-pyramid",
        choices=["jev-pyramid", "dom-only"],
        help="Vision pipeline mode (default: jev-pyramid).",
    )
    p_cul_visual_qa.set_defaults(func=cmd_cul_visual_qa)

    p_cul_find = cul_sub.add_parser("find", help="Locate a UI target inside an image using JevVisualPyramid.")
    _add_cul_common_args(p_cul_find, suppress_defaults=True)
    p_cul_find.add_argument("--image", required=True, help="Path to screenshot or UI image.")
    p_cul_find.add_argument("--query", required=True, help="Target UI element description or query.")
    p_cul_find.set_defaults(func=cmd_cul_find)

    p_cul_index = cul_sub.add_parser("index", help="Index and BM25-query UI elements via the CUL element store.")
    _add_cul_common_args(p_cul_index, suppress_defaults=True)
    p_cul_index.add_argument("--source", required=True, help="Source HTML path or localhost URL.")
    p_cul_index.add_argument("--query", required=True, help="BM25 query string.")
    p_cul_index.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_cul_index.add_argument("--limit", type=int, default=10, help="Maximum number of results (default: 10).")
    p_cul_index.set_defaults(func=cmd_cul_index)

    p_cul_pool = cul_sub.add_parser("pool", help="Run a batch of CUL tasks across a worker pool.")
    _add_cul_common_args(p_cul_pool, suppress_defaults=True)
    p_cul_pool.add_argument("--workers", type=int, required=True, help="Number of pool workers.")
    p_cul_pool.add_argument("--tasks", required=True, help="JSON array string or path to a JSON file of task objects.")
    p_cul_pool.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_cul_pool.set_defaults(func=cmd_cul_pool)

    p_cul_dispatch = cul_sub.add_parser(
        "dispatch",
        help="Dispatch a UI action via hybrid A11y -> CDP -> UIA -> Jev dirty-tile fallback.",
    )
    _add_cul_common_args(p_cul_dispatch, suppress_defaults=True)
    p_cul_dispatch.add_argument("--tab", required=True, help="Target tab identifier.")
    p_cul_dispatch.add_argument("--target", required=True, help="Target selector (e.g. role:name).")
    p_cul_dispatch.add_argument("--origin", default="http://127.0.0.1", help="Allowed origin URL.")
    p_cul_dispatch.add_argument("--db", default=None, help="Optional element store SQLite DB path.")
    p_cul_dispatch.add_argument("--fixture", default=None, help="Optional offline JSON fixture path.")
    p_cul_dispatch.add_argument(
        "--cdp-url",
        default=None,
        help="Live Chrome/CDP debugging HTTP endpoint URL (env: FRACTALPUS_CDP_URL, default: http://127.0.0.1:9222).",
    )
    p_cul_dispatch.add_argument("--force-vision", action="store_true", help="Force Jev dirty-tile vision fallback.")
    p_cul_dispatch.add_argument("--occluded", action="store_true", help="Signal that the target is occluded.")
    p_cul_dispatch.add_argument("--canvas", action="store_true", help="Signal that the target is inside a canvas.")
    p_cul_dispatch.add_argument("--unlabelled", action="store_true", help="Signal that the target is unlabelled.")
    p_cul_dispatch.set_defaults(func=cmd_cul_dispatch)

    p_cul_hunt = cul_sub.add_parser(
        "hunt",
        help="Closed-loop visual bug-hunt with anti-cheat golden-baseline firewall (S5).",
    )
    _add_cul_common_args(p_cul_hunt, suppress_defaults=True)
    p_cul_hunt.add_argument("--url", default="", help="Loopback target URL (e.g. http://127.0.0.1:8080).")
    p_cul_hunt.add_argument("--out", required=True, help="Output directory for defects JSON, PNGs, and receipts.")
    p_cul_hunt.add_argument(
        "--verify-locked",
        dest="verify_locked",
        action="store_true",
        help="Lock golden baselines/tests via eval_firewall SHA-256 manifest.",
    )
    p_cul_hunt.add_argument(
        "--golden",
        action="append",
        default=[],
        help="Path (file or directory) to pin and lock as golden baseline/test.",
    )
    p_cul_hunt.add_argument("--fixture", default=None, help="Optional offline HTML fixture path.")
    p_cul_hunt.add_argument(
        "--test-mutation",
        dest="test_mutation",
        action="append",
        default=[],
        help="Optional candidate mutation path to verify firewall blocking.",
    )
    p_cul_hunt.set_defaults(func=cmd_cul_hunt)

    p_cul_counterfactual = cul_sub.add_parser(
        "counterfactual",
        help="Run the 10-variant CDP counterfactual UI verification harness.",
    )
    p_cul_counterfactual.add_argument(
        "--rubric-path",
        dest="rubric_path",
        default=None,
        help="Optional external JSON rubric path for blind scoring.",
    )
    p_cul_counterfactual.add_argument(
        "--output",
        dest="output",
        default=None,
        help="Optional path to write the JSON receipt.",
    )
    p_cul_counterfactual.add_argument(
        "--mode",
        choices=("sequential", "parallel", "both"),
        default="both",
        help="Execution mode (default: both).",
    )
    p_cul_counterfactual.add_argument(
        "--headless",
        dest="headless",
        action="store_true",
        default=True,
        help="Run Chromium headless (default: True).",
    )
    p_cul_counterfactual.add_argument(
        "--no-headless",
        dest="headless",
        action="store_false",
        help="Run Chromium off-screen instead of headless.",
    )
    p_cul_counterfactual.set_defaults(func=cmd_cul_counterfactual)

    p_cul_ab_diff = cul_sub.add_parser(
        "ab-diff",
        help="Run a parallel 2-tab CDP A/B visual and behavioral diff.",
    )
    p_cul_ab_diff.add_argument(
        "--baseline-url",
        dest="baseline_url",
        required=True,
        help="Baseline URL for tab A.",
    )
    p_cul_ab_diff.add_argument(
        "--candidate-url",
        dest="candidate_url",
        required=True,
        help="Candidate URL for tab B.",
    )
    p_cul_ab_diff.add_argument(
        "--assertions-path",
        "--rubric-path",
        dest="assertions_path",
        default=None,
        help="Optional blind CoS assertions JSON path (alias: --rubric-path).",
    )
    p_cul_ab_diff.add_argument(
        "--journey-path",
        dest="journey_path",
        default=None,
        help="Optional semantic journey JSON path.",
    )
    p_cul_ab_diff.add_argument(
        "--output",
        dest="output",
        default=None,
        help="Optional path to write the JSON receipt.",
    )
    p_cul_ab_diff.add_argument(
        "--headless",
        dest="headless",
        action="store_true",
        default=True,
        help="Run Chromium headless (default: True).",
    )
    p_cul_ab_diff.add_argument(
        "--no-headless",
        dest="headless",
        action="store_false",
        help="Run Chromium off-screen instead of headless.",
    )
    p_cul_ab_diff.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit receipt JSON to stdout.",
    )
    p_cul_ab_diff.set_defaults(func=cmd_cul_ab_diff)

    p_cul_vtrace = cul_sub.add_parser("validate-trace", help="Validate a CUL v1 trace JSONL file.")
    p_cul_vtrace.add_argument("trace_path", help="Path to trace JSONL file.")
    p_cul_vtrace.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cul_vtrace.set_defaults(func=cmd_cul_validate_trace)

    p_cul_webrag = cul_sub.add_parser("web-rag", add_help=False, help="Forward commands to scripts/cul_web_rag.py.")
    p_cul_webrag.add_argument("cul_extra_args", nargs=argparse.REMAINDER)
    p_cul_webrag.set_defaults(func=cmd_cul_web_rag)

    p_cul_scout = cul_sub.add_parser("scout", add_help=False, help="Forward commands to scripts/cul_research_scout.py.")
    p_cul_scout.add_argument("cul_extra_args", nargs=argparse.REMAINDER)
    p_cul_scout.set_defaults(func=cmd_cul_scout)

    p_cul_multitab = cul_sub.add_parser("multitab", add_help=False, help="Forward commands to scripts/cul_multitab_cli.py.")
    p_cul_multitab.add_argument("cul_extra_args", nargs=argparse.REMAINDER)
    p_cul_multitab.set_defaults(func=cmd_cul_multitab)

    p_cul_defect = cul_sub.add_parser("defect", help="Inspect CUL defect ticket schema via fractalpus.cul.defect_ticket.")
    p_cul_defect.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cul_defect.set_defaults(func=cmd_cul_defect)

    p_cul_vgate = cul_sub.add_parser("visual-gate", help="Inspect CUL visual PR gate via fractalpus.cul.visual_pr_gate.")
    p_cul_vgate.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cul_vgate.set_defaults(func=cmd_cul_visual_gate)

    p_cul_cdp = cul_sub.add_parser("cdp", help="Inspect CUL CDP channel via fractalpus.cul.cdp_channel.")
    p_cul_cdp.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cul_cdp.set_defaults(func=cmd_cul_cdp)

    p_cul_modality = cul_sub.add_parser("modality", help="Inspect modality router via fractalpus.modality_router.")
    p_cul_modality.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cul_modality.set_defaults(func=cmd_cul_modality)

    p_cul_review_ux = cul_sub.add_parser("review-ux", help="Run UX/visual PR diff review via fractalpus.cul.visual_pr_gate and defect_ticket.")
    p_cul_review_ux.add_argument("--before", default=None, help="Optional baseline image path.")
    p_cul_review_ux.add_argument("--after", default=None, help="Optional candidate image path.")
    p_cul_review_ux.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cul_review_ux.set_defaults(func=cmd_cul_review_ux)

    p_cul_check_frames = cul_sub.add_parser("check-frames", help="Check whether two PNG frames can short-circuit via dHash.")
    p_cul_check_frames.add_argument("--prev", default=None, help="Optional previous PNG frame path.")
    p_cul_check_frames.add_argument("--curr", default=None, help="Optional current PNG frame path.")
    p_cul_check_frames.add_argument("--threshold", type=int, default=4, help="Maximum dHash Hamming distance for short-circuit (default: 4).")
    p_cul_check_frames.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cul_check_frames.set_defaults(func=cmd_cul_check_frames)

    p_cul_compare = cul_sub.add_parser("compare", help="Compare two PNG frames with 64-bit dHash and Hamming distance.")
    p_cul_compare.add_argument("--frame-a", dest="frame_a", default=None, help="Optional first PNG frame path.")
    p_cul_compare.add_argument("--frame-b", dest="frame_b", default=None, help="Optional second PNG frame path.")
    p_cul_compare.add_argument("--threshold", type=int, default=4, help="Maximum dHash Hamming distance for near-match (default: 4).")
    p_cul_compare.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cul_compare.set_defaults(func=cmd_cul_compare)

    p_cul_digest = cul_sub.add_parser("digest", help="Digest and validate CUL v1 trace NDJSON or defect ticket schema.")
    p_cul_digest.add_argument("--trace", default=None, help="Optional path to a CUL v1 trace NDJSON file.")
    p_cul_digest.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cul_digest.set_defaults(func=cmd_cul_digest)

    # bus
    if "bus" not in _cell_registered_cmds:
        p_bus = sub.add_parser("bus", add_help=False, help="Forward commands verbatim to org_bus.")
        p_bus.add_argument("bus_args", nargs=argparse.REMAINDER)
        p_bus.set_defaults(func=cmd_bus)

    # board
    if "board" not in _cell_registered_cmds:
        p_board = sub.add_parser("board", add_help=False, help="Forward commands verbatim to gh_board.")
        p_board.add_argument("board_args", nargs=argparse.REMAINDER)
        p_board.set_defaults(func=cmd_board)

    # train
    p_train = sub.add_parser("train", add_help=False, help="Forward commands verbatim to merge_train.")
    p_train.add_argument("train_args", nargs=argparse.REMAINDER)
    p_train.set_defaults(func=cmd_train)

    # watch
    p_watch = sub.add_parser("watch", add_help=False, help="Forward commands verbatim to jev_watch.")
    p_watch.add_argument("watch_args", nargs=argparse.REMAINDER)
    p_watch.set_defaults(func=cmd_watch)

    # dogfood
    p_dogfood = sub.add_parser("dogfood", help="Self-host dogfood cycle runner.")
    dogfood_sub = p_dogfood.add_subparsers(dest="dogfood_command", required=True)
    p_dogfood_run = dogfood_sub.add_parser("run", help="Run the self-host dogfood cycle.")
    p_dogfood_run.add_argument("--ops-dir", dest="ops_dir", default=None, help="Override dogfood ops directory (default: <repo_root>/.ops/dogfood).")
    p_dogfood_run.add_argument("--repo-root", dest="repo_root", default=None, help="Override repository root directory.")
    p_dogfood_run.add_argument("--unit-only", dest="unit_only", action="store_true", help="Run unit-mode checks only (disable live mode).")
    p_dogfood_run.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_dogfood_run.add_argument("--json-out", dest="json_out", default=None, help="Optional path to write JSON report atomically.")
    p_dogfood_run.set_defaults(func=cmd_dogfood_run)

    # crosscheck
    p_crosscheck = sub.add_parser("crosscheck", add_help=False, help="Forward commands verbatim to behavioral_crosscheck.")
    p_crosscheck.add_argument("crosscheck_args", nargs=argparse.REMAINDER)
    p_crosscheck.set_defaults(func=cmd_crosscheck)

    # vitals
    p_vitals = sub.add_parser("vitals", add_help=False, help="Forward commands verbatim to org_vitals.")
    p_vitals.add_argument("vitals_args", nargs=argparse.REMAINDER)
    p_vitals.set_defaults(func=cmd_vitals)

    # script (smartscripts)
    p_script = sub.add_parser(
        "script",
        help="Deprecated alias for `fractalpus smartscripts`: record, compile, run, list, inspect, heal, rollback, and stat SmartScripts.",
        description="Deprecated alias for `fractalpus smartscripts`. Prefer `fractalpus smartscripts` for new callers.",
    )
    script_sub = p_script.add_subparsers(dest="script_command", required=True)
    for _sc_name, _sc_help in (
        ("record", "Record a SmartScript workflow."),
        ("compile", "Compile a recorded SmartScript or skill trajectory."),
        ("run", "Run a compiled SmartScript."),
        ("list", "List available SmartScripts."),
        ("inspect", "Inspect a SmartScript manifest or steps."),
        ("heal", "Heal a broken SmartScript selector/step."),
        ("rollback", "Rollback a SmartScript to a prior version."),
        ("stats", "Show SmartScript execution statistics."),
    ):
        _p_sc = script_sub.add_parser(_sc_name, add_help=False, help=_sc_help)
        _p_sc.add_argument("script_args", nargs=argparse.REMAINDER)
        _p_sc.set_defaults(func=cmd_script)

    # profile (cognitive_profiler)
    p_profile = sub.add_parser("profile", help="Inspect cognitive trace profiler ledger and spend summaries.")
    p_profile.add_argument("--ledger", default=None, help="Optional cognitive trace ledger JSONL path.")
    p_profile.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_profile.set_defaults(func=cmd_profile)

    # jit (smartscripts._primitives)
    p_jit = sub.add_parser("jit", help="Run Trace JIT stack-descent ablation and guard checks.")
    p_jit.add_argument("--trials", type=int, default=5, help="Number of ablation trials (default: 5).")
    p_jit.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_jit.set_defaults(func=cmd_jit)

    # blackboard (blackboard_g1)
    p_blackboard = sub.add_parser("blackboard", help="Inspect StigmergicBlackboard and CausalGraveyard state.")
    p_blackboard.add_argument("--state-dir", dest="state_dir", default=None, help="Optional blackboard state directory.")
    p_blackboard.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_blackboard.set_defaults(func=cmd_blackboard)

    # tablets (federated_tablets)
    p_tablets = sub.add_parser("tablets", help="Inspect FederatedRegistry tablets and bundle hygiene.")
    p_tablets.add_argument("--registry-dir", dest="registry_dir", default=None, help="Optional federated tablets registry directory.")
    p_tablets.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_tablets.set_defaults(func=cmd_tablets)

    # wire (wire_protocol + wire_fleet_bridge)
    p_wire = sub.add_parser("wire", help="Run wire protocol or shadow fleet bridge commands.")
    wire_sub = p_wire.add_subparsers(dest="wire_command", required=True)
    p_wire_proto = wire_sub.add_parser("protocol", add_help=False, help="Forward commands to wire_protocol.")
    p_wire_proto.add_argument("wire_args", nargs=argparse.REMAINDER)
    p_wire_proto.set_defaults(func=cmd_wire)
    p_wire_bridge = wire_sub.add_parser("bridge", add_help=False, help="Forward commands to wire_fleet_bridge.")
    p_wire_bridge.add_argument("wire_args", nargs=argparse.REMAINDER)
    p_wire_bridge.set_defaults(func=cmd_wire)

    p_quorum = sub.add_parser("quorum", help="Run quorum_policy freshness, ballot, policy, and integrity checks.")
    quorum_sub = p_quorum.add_subparsers(dest="quorum_command", required=True)
    p_q_fresh = quorum_sub.add_parser("freshness", help="Compute or verify SHA-256 freshness hash of a file.")
    p_q_fresh.add_argument("path", help="File path to hash or verify.")
    p_q_fresh.add_argument("--expected-hash", default=None, help="Expected SHA-256 hex digest.")
    p_q_fresh.set_defaults(func=cmd_quorum)

    p_q_ballot = quorum_sub.add_parser("ballot", help="Tally a JSON list of votes via QuorumBallot.")
    p_q_ballot.add_argument("--votes", required=True, help="JSON array string or path to JSON file of vote objects.")
    p_q_ballot.add_argument("--min-voters", type=int, default=2, help="Minimum voters required (default: 2).")
    p_q_ballot.add_argument("--quorum-ratio", type=float, default=0.5, help="Approval ratio threshold (default: 0.5).")
    p_q_ballot.add_argument("--no-diverse-models", action="store_true", help="Disable diverse-model requirement.")
    p_q_ballot.set_defaults(func=cmd_quorum)

    p_q_pol_path = quorum_sub.add_parser("policy-path", help="Check a filesystem path against PolicyGate.")
    p_q_pol_path.add_argument("path", help="Path to check.")
    p_q_pol_path.add_argument("--root", action="append", dest="roots", default=None, help="Allowed root (repeatable; default: cwd).")
    p_q_pol_path.add_argument("--context", default="", help="Optional context label.")
    p_q_pol_path.set_defaults(func=cmd_quorum)

    p_q_pol_cmd = quorum_sub.add_parser("policy-cmd", help="Check a command argv against PolicyGate.")
    p_q_pol_cmd.add_argument("--allow-cmd", action="append", dest="allow_cmds", default=None, help="Allowed command name (repeatable).")
    p_q_pol_cmd.add_argument("--context", default="", help="Optional context label.")
    p_q_pol_cmd.add_argument("cmd_argv", nargs=argparse.REMAINDER, help="Command argv to check.")
    p_q_pol_cmd.set_defaults(func=cmd_quorum)

    p_q_integ = quorum_sub.add_parser("integrity", help="Check a Python file for stub/integrity issues via IntegrityCheck.")
    p_q_integ.add_argument("path", help="Python file path to inspect.")
    p_q_integ.set_defaults(func=cmd_quorum)

    p_shadow_rsi = sub.add_parser("shadow-rsi", add_help=False, help="Run offline Shadow RSI Daemon on telemetry runs.")
    p_shadow_rsi.add_argument("shadow_rsi_args", nargs=argparse.REMAINDER)
    p_shadow_rsi.set_defaults(func=cmd_shadow_rsi)

    p_experiment_scientist = sub.add_parser("experiment-scientist", add_help=False, help="Forward commands to fractalpus.rsi.experiment.")
    p_experiment_scientist.add_argument("experiment_scientist_args", nargs=argparse.REMAINDER)
    p_experiment_scientist.set_defaults(func=cmd_experiment_scientist)

    p_topology = sub.add_parser("topology", add_help=False, help="Forward commands to fractalpus.topology_router.")
    p_topology.add_argument("topology_args", nargs=argparse.REMAINDER)
    p_topology.set_defaults(func=cmd_topology)

    p_causal_replay = sub.add_parser("causal-replay", add_help=False, help="Forward commands to fractalpus.causal_replay.")
    p_causal_replay.add_argument("causal_replay_args", nargs=argparse.REMAINDER)
    p_causal_replay.set_defaults(func=cmd_causal_replay)

    p_proof_verify = sub.add_parser("proof-verify", add_help=False, help="Forward commands to fractalpus.proof_verifier.")
    p_proof_verify.add_argument("proof_verify_args", nargs=argparse.REMAINDER)
    p_proof_verify.set_defaults(func=cmd_proof_verify)

    p_autocurriculum = sub.add_parser("autocurriculum", add_help=False, help="Forward commands to benchmarks.azr_autocurriculum_w21c.")
    p_autocurriculum.add_argument("autocurriculum_args", nargs=argparse.REMAINDER)
    p_autocurriculum.set_defaults(func=cmd_autocurriculum)

    p_stigmergy = sub.add_parser("stigmergy", add_help=False, help="Forward commands to fractalpus.pheromones.")
    p_stigmergy.add_argument("stigmergy_args", nargs=argparse.REMAINDER)
    p_stigmergy.set_defaults(func=cmd_stigmergy)

    # team (multi-human co-swarm)
    p_team = sub.add_parser("team", help="Multi-human co-swarm join, lease, renew, release, status, and branch.")
    team_sub = p_team.add_subparsers(dest="team_command", required=True)

    p_team_join = team_sub.add_parser("join", help="Register local GitHub handle in gitignored .ops/fractalpus.local.json.")
    p_team_join.add_argument("--handle", required=True, help="GitHub handle.")
    p_team_join.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_join.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_join.set_defaults(func=cmd_team)

    p_team_lease = team_sub.add_parser("lease", help="Acquire a glob lease for a GitHub issue.")
    p_team_lease.add_argument("--issue", type=int, required=True, help="GitHub issue number.")
    p_team_lease.add_argument("--glob", action="append", default=[], help="Owned file glob pattern (repeatable).")
    p_team_lease.add_argument("--globs", default=None, help="Comma-separated list of owned file glob patterns.")
    p_team_lease.add_argument("--ttl", default=None, help="Lease TTL (seconds or duration like 60m, 1h).")
    p_team_lease.add_argument("--handle", default=None, help="Override GitHub handle.")
    p_team_lease.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_lease.add_argument("--github-repo", dest="github_repo", default=None, help="Override GitHub owner/repo.")
    p_team_lease.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_lease.set_defaults(func=cmd_team)

    p_team_renew = team_sub.add_parser("renew", help="Renew an existing glob lease.")
    p_team_renew.add_argument("--issue", type=int, required=True, help="GitHub issue number.")
    p_team_renew.add_argument("--ttl", default=None, help="Lease TTL (seconds or duration like 60m, 1h).")
    p_team_renew.add_argument("--fencing-token", dest="fencing_token", type=int, default=None, help="Expected fencing token.")
    p_team_renew.add_argument("--handle", default=None, help="Override GitHub handle.")
    p_team_renew.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_renew.add_argument("--github-repo", dest="github_repo", default=None, help="Override GitHub owner/repo.")
    p_team_renew.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_renew.set_defaults(func=cmd_team)

    p_team_release = team_sub.add_parser("release", help="Release an existing glob lease.")
    p_team_release.add_argument("--issue", type=int, required=True, help="GitHub issue number.")
    p_team_release.add_argument("--fencing-token", dest="fencing_token", type=int, default=None, help="Expected fencing token.")
    p_team_release.add_argument("--handle", default=None, help="Override GitHub handle.")
    p_team_release.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_release.add_argument("--github-repo", dest="github_repo", default=None, help="Override GitHub owner/repo.")
    p_team_release.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_release.set_defaults(func=cmd_team)

    p_team_status = team_sub.add_parser("status", help="Show active (or expired) team leases.")
    p_team_status.add_argument("--issue", type=int, default=None, help="Filter by GitHub issue number.")
    p_team_status.add_argument("--handle", default=None, help="Filter by GitHub handle.")
    p_team_status.add_argument("--include-expired", dest="include_expired", action="store_true", help="Include expired leases.")
    p_team_status.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_status.add_argument("--github-repo", dest="github_repo", default=None, help="Override GitHub owner/repo.")
    p_team_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_status.set_defaults(func=cmd_team)

    p_team_branch = team_sub.add_parser("branch", help="Compute or validate a namespaced swarm/<handle>/<slug> branch.")
    p_team_branch.add_argument("--slug", required=True, help="Branch slug or full swarm/<handle>/<slug> name.")
    p_team_branch.add_argument("--handle", default=None, help="Override GitHub handle.")
    p_team_branch.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_team_branch.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_team_branch.set_defaults(func=cmd_team)

    # contribute (contributor economy)
    p_contribute = sub.add_parser(
        "contribute",
        help="Contributor economy: claim issues, check status, verify PRs, reputation, and gates.",
    )
    p_contribute.add_argument("--claim", dest="claim_issue", default=None, help="Shortcut to claim an issue ID.")
    p_contribute.add_argument("--handle", default=None, help="Contributor GitHub handle.")
    p_contribute.add_argument("--globs", default=None, help="Comma-separated list of owned file glob patterns.")
    p_contribute.add_argument("--ttl", default=None, help="Claim TTL (seconds or duration like 60m, 1h).")
    p_contribute.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
    p_contribute.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_contribute.set_defaults(func=cmd_contribute, contribute_command=None)
    contribute_sub = p_contribute.add_subparsers(dest="contribute_command", required=False)

    p_contrib_claim = contribute_sub.add_parser("claim", help="Claim an issue for a contributor.")
    p_contrib_claim.add_argument("issue_id", nargs="?", default=None, help="Issue ID to claim.")
    p_contrib_claim.add_argument("--issue", default=None, help="Issue ID to claim.")
    p_contrib_claim.add_argument("--handle", default=None, help="Contributor GitHub handle.")
    p_contrib_claim.add_argument("--globs", default=None, help="Comma-separated list of owned file glob patterns.")
    p_contrib_claim.add_argument("--ttl", default=None, help="Claim TTL (seconds or duration like 60m, 1h).")
    p_contrib_claim.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
    p_contrib_claim.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_contrib_claim.set_defaults(func=cmd_contribute)

    p_contrib_status = contribute_sub.add_parser("status", help="Show contributor economy claim status.")
    p_contrib_status.add_argument("--issue", default=None, help="Filter by issue ID.")
    p_contrib_status.add_argument("--handle", default=None, help="Filter by contributor GitHub handle.")
    p_contrib_status.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
    p_contrib_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_contrib_status.set_defaults(func=cmd_contribute)

    p_contrib_verify = contribute_sub.add_parser("verify-pr", help="Verify PR diff files against active claims.")
    p_contrib_verify.add_argument("--diff-files", dest="diff_files", default=None, help="Comma-separated changed file paths.")
    p_contrib_verify.add_argument("--handle", default=None, help="Contributor GitHub handle.")
    p_contrib_verify.add_argument("--diff-file", dest="diff_file", default=None, help="Path to a unified diff file.")
    p_contrib_verify.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
    p_contrib_verify.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_contrib_verify.set_defaults(func=cmd_contribute)

    p_contrib_rep = contribute_sub.add_parser("reputation", help="Inspect contributor reputation.")
    p_contrib_rep.add_argument("--handle", default=None, help="Contributor GitHub handle.")
    p_contrib_rep.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
    p_contrib_rep.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_contrib_rep.set_defaults(func=cmd_contribute)

    p_contrib_gate = contribute_sub.add_parser("gate", help="Run contributor economy & Borax gate checks.")
    p_contrib_gate.add_argument("--diff-files", dest="diff_files", default=None, help="Comma-separated changed file paths.")
    p_contrib_gate.add_argument("--contributor", "--handle", dest="handle", default=None, help="Contributor GitHub handle.")
    p_contrib_gate.add_argument("--diff-file", dest="diff_file", default=None, help="Path to a unified diff file.")
    p_contrib_gate.add_argument("--ledger", default=None, help="Path to contributor economy ledger.")
    p_contrib_gate.add_argument("--no-borax", dest="no_borax", action="store_true", help="Skip Borax anti-slop gate check.")
    p_contrib_gate.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_contrib_gate.set_defaults(func=cmd_contribute)

    # ship
    p_ship = sub.add_parser("ship", help="Idempotently ship a PR: pre-check, verify checks, squash merge, and clean up.")
    p_ship.add_argument("pr", help="PR number to ship.")
    p_ship.add_argument("--base", default="main", help="Base branch (default: main).")
    p_ship.add_argument("--repo", default=None, help="GitHub repository (owner/repo).")
    p_ship.add_argument("--dry-run", dest="dry_run", action="store_true", help="Run pre-checks without mutating.")
    p_ship.add_argument("--json", action="store_true", help="Emit JSON receipt.")
    p_ship.add_argument("--allow-offline-checks", dest="allow_offline_checks", action="store_true", help="Allow offline check receipt.")
    p_ship.add_argument("--check-receipt", dest="check_receipt", default=None, help="Path to offline check receipt JSON.")
    p_ship.add_argument("--close-issue", dest="close_issue", action="append", type=int, default=[], help="Issue number to close (repeatable; Mega-Epics protected).")
    p_ship.add_argument("--worktree", default=None, help="Optional worktree path for Windows-safe cleanup.")
    p_ship.add_argument("--post-sha-issue", dest="post_sha_issue", type=int, default=None, help="Optional issue number to post merge SHA receipt.")
    p_ship.set_defaults(func=cmd_ship)

    # worktree gc
    p_worktree = sub.add_parser("worktree", aliases=["worktrees"], help="Worktree management commands.")
    worktree_sub = p_worktree.add_subparsers(dest="worktree_command", required=True)
    p_wt_gc = worktree_sub.add_parser("gc", help="Garbage-collect git worktrees safely.")
    p_wt_gc.add_argument("--repo", default=".", help="Repository directory (default: .).")
    p_wt_gc.add_argument("--worktree-root", dest="worktree_root", default=None, help="Worktree root directory.")
    wt_mode = p_wt_gc.add_mutually_exclusive_group()
    wt_mode.add_argument("--merged-only", dest="merged_only", action="store_true", default=True, help="Only remove merged worktrees (default).")
    wt_mode.add_argument("--all", action="store_true", help="Remove all removable worktrees.")
    p_wt_gc.add_argument("--dry-run", dest="dry_run", action="store_true", help="Dry run without deleting.")
    p_wt_gc.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_wt_gc.set_defaults(func=cmd_worktree_gc)

    # onboard
    p_onboard = sub.add_parser("onboard", help="Onboard a repository to Fractalpus.")
    p_onboard.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_onboard.add_argument("--airgap", action="store_true", help="Configure airgap privacy mode.")
    p_onboard.add_argument("--target-schema", dest="target_schema", default="2.0", help="Target schema version (default: 2.0).")
    p_onboard.add_argument("--dry-run", dest="dry_run", action="store_true", help="Dry run without writing files.")
    p_onboard.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_onboard.set_defaults(func=cmd_onboard)

    # benchmark
    p_benchmark = sub.add_parser("benchmark", help="Run closed-loop org benchmark or fault-injection suite.")
    p_benchmark.add_argument("--waves", type=int, default=3, help="Number of benchmark waves (default: 3).")
    p_benchmark.add_argument("--fault-injection", dest="fault_injection", action="store_true", help="Run adversarial fault-injection suite.")
    p_benchmark.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_benchmark.set_defaults(func=cmd_benchmark)

    # discover
    p_discover = sub.add_parser("discover", help="Probe environment harnesses, analyze primitive gaps, or export cross-harness bridges.")
    p_discover.add_argument("--repo", default=".", help="Target repository directory (default: .).")
    p_discover.add_argument("--export-bridges", dest="export_bridges", action="store_true", help="Generate or verify cross-harness bridges.")
    p_discover.add_argument("--harnesses", default=None, help="Comma-separated harness list (e.g., codex,claude,cursor).")
    p_discover.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview bridge actions without writing files.")
    p_discover.add_argument("--check", action="store_true", help="Verify bridge drift; exit 2 if missing or drifted.")
    p_discover.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_discover.add_argument("--out", default="", help="Optional output file path (written as UTF-8 without BOM).")
    p_discover.set_defaults(func=cmd_discover)

    p_pr = sub.add_parser("peer-review", help="Configure and run external cross-family peer reviewers.")
    pr_sub = p_pr.add_subparsers(dest="peer_review_command", required=True)

    p_pr_enable = pr_sub.add_parser("enable", help="Enable a peer reviewer provider in .ops/fractalpus.json.")
    p_pr_enable.add_argument("provider", choices=["claude-code", "codex"], help="Peer reviewer provider.")
    p_pr_enable.add_argument("--model", default=None, help="Optional default model override.")
    p_pr_enable.add_argument("--effort", default=None, help="Optional default effort override.")
    p_pr_enable.add_argument("--repo", default=None, help="Target repository directory (default: cwd).")
    p_pr_enable.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_pr_enable.set_defaults(func=cmd_peer_review_enable)

    p_pr_disable = pr_sub.add_parser("disable", help="Disable a peer reviewer provider in .ops/fractalpus.json.")
    p_pr_disable.add_argument("provider", choices=["claude-code", "codex"], help="Peer reviewer provider.")
    p_pr_disable.add_argument("--repo", default=None, help="Target repository directory (default: cwd).")
    p_pr_disable.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_pr_disable.set_defaults(func=cmd_peer_review_disable)

    p_pr_status = pr_sub.add_parser("status", help="Show peer reviewer configuration and CLI availability.")
    p_pr_status.add_argument("--repo", default=None, help="Target repository directory (default: cwd).")
    p_pr_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_pr_status.set_defaults(func=cmd_peer_review_status)

    p_pr_run = pr_sub.add_parser("run", help="Run an external cross-family peer review.")
    p_pr_run.add_argument("--provider", choices=["auto", "claude-code", "codex"], default="auto", help="Provider.")
    p_pr_run.add_argument("--model", default=None, help="Model override.")
    p_pr_run.add_argument(
        "--effort",
        choices=["auto", "low", "medium", "high", "xhigh"],
        default="auto",
        help="Reasoning effort.",
    )
    p_pr_run.add_argument(
        "--scope",
        choices=["pr", "plan", "forensics", "diff"],
        default="pr",
        help="Review scope.",
    )
    p_pr_run.add_argument("--prompt", default=None, help="Custom review prompt.")
    p_pr_run.add_argument("--pr", default=None, help="PR number or URL.")
    p_pr_run.add_argument("--base", default=None, help="Base branch/ref for diff.")
    p_pr_run.add_argument("--force", action="store_true", help="Run even if disabled in config.")
    p_pr_run.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview command without running.")
    p_pr_run.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_pr_run.add_argument("--repo", default=None, help="Target repository directory (default: cwd).")
    p_pr_run.set_defaults(func=cmd_peer_review_run)

    # v3.0.0 unified CLI organs (lazy imports inside handlers)
    p_jev = sub.add_parser("jev", help="Jev calibration and conformal gate commands.")
    jev_sub = p_jev.add_subparsers(dest="jev_command", required=True)
    p_jev_cal = jev_sub.add_parser("calibrate", help="Run conformal gate calibration check.")
    p_jev_cal.add_argument("--receipts", default=None, help="Optional receipts JSONL path.")
    p_jev_cal.add_argument("--alpha", type=float, default=0.1, help="Miscoverage rate alpha (default: 0.1).")
    p_jev_cal.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_jev_cal.set_defaults(func=cmd_jev_calibrate)
    p_jev_probe = jev_sub.add_parser("probe", help="Run a live Jev text or vision probe with receipt logging.")
    p_jev_probe.add_argument("--mode", choices=("text", "vision"), default="text", help="Probe mode (text or vision).")
    p_jev_probe.add_argument("--prompt", default=None, help="Optional prompt text.")
    p_jev_probe.add_argument("--image", default=None, help="Optional image path for vision probe.")
    p_jev_probe.add_argument("--model", default=None, help="Optional model identifier.")
    p_jev_probe.add_argument("--receipts", default=None, help="Optional receipts JSONL path.")
    p_jev_probe.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_jev_probe.set_defaults(func=cmd_jev_probe)
    p_jev_rec = jev_sub.add_parser("receipts", add_help=False, help="Forward commands to scripts/jev_receipts.py.")
    p_jev_rec.add_argument("receipts_args", nargs=argparse.REMAINDER)
    p_jev_rec.set_defaults(func=cmd_jev_receipts)

    p_eval = sub.add_parser("eval", help="Run Frontier Arena v2 evaluation harness.")
    p_eval.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_eval.set_defaults(func=cmd_eval)

    p_spec = sub.add_parser("specialization", help="Specialization selector and topology ledger.")
    spec_sub = p_spec.add_subparsers(dest="spec_command", required=True)
    p_spec_sel = spec_sub.add_parser("select", help="Select specialist overlay.")
    p_spec_sel.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_spec_sel.set_defaults(func=cmd_specialization)
    p_spec_sc = spec_sub.add_parser("scorecard", help="Read topology ledger scorecard.")
    p_spec_sc.add_argument("--ledger", default=None, help="Optional topology ledger JSONL path.")
    p_spec_sc.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_spec_sc.set_defaults(func=cmd_specialization)
    p_spec_prop = spec_sub.add_parser("propose", help="Inspect role overlay proposal API via scripts/role_overlay.py.")
    p_spec_prop.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_spec_prop.set_defaults(func=cmd_specialization_propose)
    p_spec_eval = spec_sub.add_parser("eval", add_help=False, help="Forward commands to scripts/specialization_eval_arena.py.")
    p_spec_eval.add_argument("spec_args", nargs=argparse.REMAINDER)
    p_spec_eval.set_defaults(func=cmd_specialization_eval)

    p_graveyard = sub.add_parser("graveyard", add_help=False, help="Forward commands to scripts/graveyard_graph.py.")
    p_graveyard.add_argument("graveyard_args", nargs=argparse.REMAINDER)
    p_graveyard.set_defaults(func=cmd_graveyard)

    p_scar = sub.add_parser("scar", help="CI failure triage and scar harvester commands.")
    scar_sub = p_scar.add_subparsers(dest="scar_command", required=True)
    p_scar_triage = scar_sub.add_parser("triage", add_help=False, help="Forward commands to scripts/ci_failure_triage.py.")
    p_scar_triage.add_argument("scar_args", nargs=argparse.REMAINDER)
    p_scar_triage.set_defaults(func=cmd_scar_triage)
    p_scar_draft = scar_sub.add_parser("draft-repro", add_help=False, help="Forward commands to scripts/scar_harvester.py.")
    p_scar_draft.add_argument("scar_args", nargs=argparse.REMAINDER)
    p_scar_draft.set_defaults(func=cmd_scar_draft_repro)

    if "smartscripts" not in _cell_registered_cmds:
        p_smartscripts = sub.add_parser("smartscripts", add_help=False, help="Forward commands to fractalpus.smartscripts.__main__.")
        p_smartscripts.add_argument("smartscripts_args", nargs=argparse.REMAINDER)
        p_smartscripts.set_defaults(func=cmd_smartscripts)

    p_pheromones = sub.add_parser("pheromones", add_help=False, help="Forward commands to fractalpus.pheromones.")
    p_pheromones.add_argument("pheromones_args", nargs=argparse.REMAINDER)
    p_pheromones.set_defaults(func=cmd_pheromones)

    p_route = sub.add_parser("route", help="Adaptive routing economy, budget ledger, and feature extraction.")
    route_sub = p_route.add_subparsers(dest="route_command", required=True)
    p_route_rec = route_sub.add_parser("recommend", help="Inspect routing economy and feature extraction APIs.")
    p_route_rec.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_route_rec.set_defaults(func=cmd_route)
    p_route_ledger = route_sub.add_parser("ledger", help="Inspect budget ledger APIs.")
    p_route_ledger.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_route_ledger.set_defaults(func=cmd_route)
    p_route_budget = route_sub.add_parser("budget", help="Inspect budget reservation and commit APIs.")
    p_route_budget.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_route_budget.set_defaults(func=cmd_route)

    p_race = sub.add_parser("race", add_help=False, help="Forward commands to scripts/speculative_race.py.")
    p_race.add_argument("race_args", nargs=argparse.REMAINDER)
    p_race.set_defaults(func=cmd_race)

    p_capsule = sub.add_parser("capsule", help="Shift capsule build/verify APIs via fractalpus.shift_capsule.")
    p_capsule.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_capsule.set_defaults(func=cmd_capsule)

    p_ci = sub.add_parser("ci", help="Incremental CI, local CI runner, and repo dependency graph.")
    ci_sub = p_ci.add_subparsers(dest="ci_command", required=True)
    p_ci_affected = ci_sub.add_parser("affected", help="Inspect incremental CI affected test selection APIs.")
    p_ci_affected.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ci_affected.set_defaults(func=cmd_ci_affected)
    p_ci_local_sub = ci_sub.add_parser("local", add_help=False, help="Forward commands to fractalpus.ci_local.")
    p_ci_local_sub.add_argument("ci_args", nargs=argparse.REMAINDER)
    p_ci_local_sub.set_defaults(func=cmd_ci_local_sub)
    p_ci_graph = ci_sub.add_parser("graph", add_help=False, help="Forward commands to scripts/repo_graph.py.")
    p_ci_graph.add_argument("ci_args", nargs=argparse.REMAINDER)
    p_ci_graph.set_defaults(func=cmd_ci_graph)

    p_rsi = sub.add_parser("rsi", add_help=False, help="Forward commands to fractalpus.rsi.cli.")
    p_rsi.add_argument("rsi_args", nargs=argparse.REMAINDER)
    p_rsi.set_defaults(func=cmd_rsi)

    p_v3_status = sub.add_parser("v3-status", help="Fast v3 status via fractalpus.status_reader.")
    p_v3_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_v3_status.set_defaults(func=cmd_v3_status)

    p_v3_doctor = sub.add_parser("v3-doctor", help="v3 diagnostics via fractalpus.doctor.")
    p_v3_doctor.add_argument("--fix", action="store_true", help="Apply safe auto-fixes.")
    p_v3_doctor.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_v3_doctor.set_defaults(func=cmd_v3_doctor)

    p_v3_probes = sub.add_parser("live-probes", help="Run live capability probes via fractalpus.live_probes.")
    p_v3_probes.add_argument("--live-network", "--include-network", dest="live_network", action="store_true", help="Include live network capability probes.")
    p_v3_probes.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_v3_probes.set_defaults(func=cmd_live_probes)

    _register_hands_subparser(sub)
    return parser


def cmd_cul_validate_trace(args: argparse.Namespace) -> int:
    from fractalpus.cul.trace_validator import serialize_trace_v1, validate_trace_v1

    path = Path(args.trace_path)
    if not path.is_file():
        print(json.dumps({"ok": False, "error": f"trace file not found: {path}"}))
        return 1
    results = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        ok, err = validate_trace_v1(obj)
        results.append({"ok": ok, "error": err, "serialized_len": len(serialize_trace_v1(obj)) if ok else 0})
    all_ok = all(r["ok"] for r in results)
    if getattr(args, "json", False):
        print(json.dumps({"ok": all_ok, "count": len(results), "results": results}, indent=2))
    else:
        print(f"validate-trace ok={all_ok} count={len(results)}")
    return 0 if all_ok else 1


def cmd_jev_calibrate(args: argparse.Namespace) -> int:
    from fractalpus.jev_adapter import run_cli_jev_calibrate

    payload = run_cli_jev_calibrate(
        repo_root=Path.cwd(),
        receipts_path=getattr(args, "receipts", None),
        alpha=float(getattr(args, "alpha", 0.1)),
    )
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(
            f"jev calibrate ok={payload.get('ok')} "
            f"count={payload.get('count', '?')} "
            f"threshold={payload.get('threshold', '?')}"
        )
    return 0 if payload.get("ok") else 1


def cmd_jev_probe(args: argparse.Namespace) -> int:
    from fractalpus.jev_adapter import run_cli_jev_probe

    payload = run_cli_jev_probe(
        repo_root=Path.cwd(),
        mode=str(getattr(args, "mode", "text") or "text"),
        prompt=getattr(args, "prompt", None),
        image=getattr(args, "image", None),
        model=getattr(args, "model", None),
        receipts_path=getattr(args, "receipts", None),
    )
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(
            f"jev probe ok={payload.get('ok')} "
            f"mode={payload.get('mode', getattr(args, 'mode', 'text'))} "
            f"model={payload.get('model', getattr(args, 'model', ''))}"
        )
    return 0 if payload.get("ok") else 1


def cmd_eval(args: argparse.Namespace) -> int:
    from fractalpus.frontier_arena_v2 import FrontierArenaV2

    payload = {"ok": True, "arena": FrontierArenaV2.__name__}
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"eval arena ready={payload['arena']}")
    return 0


def cmd_specialization(args: argparse.Namespace) -> int:
    from fractalpus.specialization_selector import SpecializationStore, select_specialist
    from fractalpus.topology_ledger import append_ledger_record, read_ledger_records, validate_ledger_file

    subcmd = getattr(args, "spec_command", "select")
    if subcmd == "scorecard":
        ledger_path = Path(args.ledger) if getattr(args, "ledger", None) else Path(".ops/topology_ledger.jsonl")
        valid = validate_ledger_file(ledger_path) if ledger_path.is_file() else True
        records = read_ledger_records(ledger_path) if ledger_path.is_file() else []
        payload = {"ok": bool(valid), "records": len(records), "ledger": str(ledger_path)}
    else:
        payload = {
            "ok": True,
            "store": SpecializationStore.__name__,
            "selector": select_specialist.__name__,
            "append_fn": append_ledger_record.__name__,
        }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"specialization {subcmd} ok={payload['ok']}")
    return 0 if payload.get("ok", True) else 1


def cmd_rsi(args: argparse.Namespace) -> int:
    rsi_mod = _import_fractalpus_module("rsi.cli")
    return _invoke_module_main_with_prog(
        rsi_mod,
        rsi_mod.main,
        list(getattr(args, "rsi_args", []) or []),
        prog_label="fractalpus rsi",
    )


def cmd_v3_status(args: argparse.Namespace) -> int:
    sr_mod = _import_fractalpus_module("status_reader")
    payload = sr_mod.read_status(Path.cwd())
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        fmt = getattr(sr_mod, "format_v3_status_human", None) or sr_mod.format_dad
        print(fmt(payload))
    return 0


def cmd_v3_doctor(args: argparse.Namespace) -> int:
    from fractalpus.doctor import run_doctor

    payload = run_doctor(Path.cwd(), fix=bool(getattr(args, "fix", False)))
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"doctor ok={payload.get('ok', True)}")
    if isinstance(payload, dict) and "exit_code" in payload:
        return int(payload["exit_code"])
    return 0 if payload.get("ok", True) else 1


def cmd_live_probes(args: argparse.Namespace) -> int:
    import inspect

    from fractalpus.live_probes import run_live_probes

    kwargs: dict[str, Any] = {
        "include_network": bool(getattr(args, "live_network", False)),
    }
    try:
        params = inspect.signature(run_live_probes).parameters
    except (TypeError, ValueError):
        params = {}
    if "command_name" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        kwargs["command_name"] = "fractalpus live-probes"
    payload = run_live_probes(**kwargs)
    if isinstance(payload, dict):
        payload["command"] = "fractalpus live-probes"
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"live-probes ok={payload.get('ok', True)}")
    return 0 if payload.get("ok", True) else 1


def cmd_jev_receipts(args: argparse.Namespace) -> int:
    return _dispatch_script_main(
        "jev_receipts",
        list(getattr(args, "receipts_args", []) or []),
        prog_label="fractalpus jev receipts",
        pass_argv=True,
    )


def cmd_graveyard(args: argparse.Namespace) -> int:
    return _dispatch_graveyard(list(getattr(args, "graveyard_args", []) or []))


def cmd_scar_triage(args: argparse.Namespace) -> int:
    return _dispatch_script_main(
        "ci_failure_triage",
        list(getattr(args, "scar_args", []) or []),
        prog_label="fractalpus scar triage",
        pass_argv=True,
    )


def cmd_scar_draft_repro(args: argparse.Namespace) -> int:
    return _dispatch_script_main(
        "scar_harvester",
        list(getattr(args, "scar_args", []) or []),
        prog_label="fractalpus scar draft-repro",
        pass_argv=True,
    )


def cmd_smartscripts(args: argparse.Namespace) -> int:
    return _dispatch_smartscripts(list(getattr(args, "smartscripts_args", []) or []))


def cmd_pheromones(args: argparse.Namespace) -> int:
    return _dispatch_pheromones(list(getattr(args, "pheromones_args", []) or []))


def cmd_route(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "route_command", "recommend")
    if subcmd == "recommend":
        jf_mod = _import_fractalpus_module("jev_features")
        re_mod = _import_fractalpus_module("routing_economy")
        payload = {
            "ok": True,
            "subcommand": "recommend",
            "economy": re_mod.RoutingEconomy.__name__,
            "filter_fn": re_mod.filter_allowed_arms.__name__,
            "feature_fn": getattr(jf_mod, "extract_routing_feature_vector", getattr(jf_mod, "extract_topology_features")).__name__,
            "topology_fn": jf_mod.extract_topology_features.__name__,
        }
    else:
        bl_mod = _import_fractalpus_module("budget.ledger")
        payload = {
            "ok": True,
            "subcommand": subcmd,
            "ledger": bl_mod.BudgetLedger.__name__,
            "snapshot": bl_mod.BudgetSnapshot.__name__,
            "receipt": bl_mod.CommitReceipt.__name__,
            "reservation": bl_mod.ReservationHandle.__name__,
        }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"route {subcmd} ok={payload['ok']}")
    return 0


def cmd_race(args: argparse.Namespace) -> int:
    return _dispatch_race(list(getattr(args, "race_args", []) or []))


def cmd_capsule(args: argparse.Namespace) -> int:
    sc_mod = _import_fractalpus_module("shift_capsule")
    payload = {
        "ok": True,
        "schema": sc_mod.ShiftCapsuleV1.__name__,
        "build_fn": sc_mod.build_shift_capsule.__name__,
        "verify_fn": sc_mod.verify_shift_capsule.__name__,
        "load_fn": sc_mod.load_shift_capsule.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"capsule ready schema={payload['schema']}")
    return 0


def cmd_ci_affected(args: argparse.Namespace) -> int:
    ic_mod = _import_fractalpus_module("incremental_ci")
    payload = {
        "ok": True,
        "discover_fn": ic_mod.discover_changed_files.__name__,
        "graph_fn": ic_mod.build_import_graph.__name__,
        "select_fn": ic_mod.select_affected_tests.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"ci affected ready select_fn={payload['select_fn']}")
    return 0


def cmd_ci_local_sub(args: argparse.Namespace) -> int:
    return _dispatch_ci_local(list(getattr(args, "ci_args", []) or []))


def cmd_ci_graph(args: argparse.Namespace) -> int:
    return _dispatch_script_main(
        "repo_graph",
        list(getattr(args, "ci_args", []) or []),
        prog_label="fractalpus ci graph",
        pass_argv=True,
    )


def cmd_cul_web_rag(args: argparse.Namespace) -> int:
    return _dispatch_script_main(
        "cul_web_rag",
        list(getattr(args, "cul_extra_args", []) or []),
        prog_label="fractalpus cul web-rag",
        pass_argv=True,
    )


def cmd_cul_scout(args: argparse.Namespace) -> int:
    return _dispatch_script_main(
        "cul_research_scout",
        list(getattr(args, "cul_extra_args", []) or []),
        prog_label="fractalpus cul scout",
        pass_argv=True,
    )


def cmd_cul_multitab(args: argparse.Namespace) -> int:
    return _dispatch_script_main(
        "cul_multitab_cli",
        list(getattr(args, "cul_extra_args", []) or []),
        prog_label="fractalpus cul multitab",
        pass_argv=True,
    )


def cmd_cul_defect(args: argparse.Namespace) -> int:
    dt_mod = _import_fractalpus_module("cul.defect_ticket")
    payload = {
        "ok": True,
        "ticket": dt_mod.DefectTicket.__name__,
        "build_fn": dt_mod.build_defect_ticket.__name__,
        "validate_fn": dt_mod.validate_defect_ticket.__name__,
        "detect_fn": dt_mod.detect_all_defect_classes.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"cul defect ready ticket={payload['ticket']}")
    return 0


def cmd_cul_visual_gate(args: argparse.Namespace) -> int:
    vg_mod = _import_fractalpus_module("cul.visual_pr_gate")
    payload = {
        "ok": True,
        "gate": vg_mod.VisualPrGate.__name__,
        "image_diff_fn": vg_mod.compute_image_diff_metrics.__name__,
        "html_diff_fn": vg_mod.diff_html_snapshots.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"cul visual-gate ready gate={payload['gate']}")
    return 0


def cmd_cul_cdp(args: argparse.Namespace) -> int:
    cdp_mod = _import_fractalpus_module("cul.cdp_channel")
    payload = {
        "ok": True,
        "manager": cdp_mod.CDPChannelManager.__name__,
        "session": cdp_mod.CDPTabSession.__name__,
        "probe_fn": cdp_mod.probe_rendered_browser.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"cul cdp ready manager={payload['manager']}")
    return 0


def cmd_cul_modality(args: argparse.Namespace) -> int:
    mr_mod = _import_fractalpus_module("modality_router")
    payload = {
        "ok": True,
        "router": mr_mod.ModalityRouter.__name__,
        "request": mr_mod.ModalityRouteRequest.__name__,
        "budget": mr_mod.ModalityBudget.__name__,
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"cul modality ready router={payload['router']}")
    return 0


def cmd_cul_review_ux(args: argparse.Namespace) -> int:
    vg_mod = _import_fractalpus_module("cul.visual_pr_gate")
    dt_mod = _import_fractalpus_module("cul.defect_ticket")
    before = getattr(args, "before", None)
    after = getattr(args, "after", None)
    if before and after:
        metrics = vg_mod.compute_image_diff_metrics(Path(before), Path(after))
        payload: dict[str, Any] = {
            "ok": True,
            "before": str(before),
            "after": str(after),
            "metrics": metrics,
        }
    else:
        payload = {
            "ok": True,
            "gate": vg_mod.VisualPrGate.__name__,
            "image_diff_fn": vg_mod.compute_image_diff_metrics.__name__,
            "html_diff_fn": vg_mod.diff_html_snapshots.__name__,
            "detect_fn": dt_mod.detect_all_defect_classes.__name__,
        }
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"cul review-ux ok={payload['ok']}")
    return 0


def _emit_cul_frame_io_error(
    args: argparse.Namespace,
    cmd_name: str,
    path: str | Path,
    exc: OSError,
) -> int:
    err_path = str(getattr(exc, "filename", None) or path)
    payload: dict[str, Any] = {
        "ok": False,
        "error": str(exc),
        "path": err_path,
    }
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(f"cul {cmd_name} error: {payload['error']} ({err_path})", file=sys.stderr)
    return 1


def cmd_cul_check_frames(args: argparse.Namespace) -> int:
    jvp_mod = _import_fractalpus_module("cul.jev_vision_pyramid")
    prev_path = getattr(args, "prev", None)
    curr_path = getattr(args, "curr", None)
    threshold = int(getattr(args, "threshold", 4))
    if prev_path and curr_path:
        for candidate in (prev_path, curr_path):
            if not Path(candidate).is_file():
                return _emit_cul_frame_io_error(
                    args,
                    "check-frames",
                    candidate,
                    FileNotFoundError(2, "No such file or directory", str(candidate)),
                )
        try:
            short_circuit, reason, meta = jvp_mod.should_short_circuit_frames(
                Path(prev_path),
                Path(curr_path),
                dhash_max_hamming=threshold,
            )
        except OSError as exc:
            return _emit_cul_frame_io_error(args, "check-frames", prev_path, exc)
        payload: dict[str, Any] = {
            "ok": True,
            "short_circuit": short_circuit,
            "reason": reason,
            "threshold": threshold,
            "metadata": meta,
        }
    else:
        payload = {
            "ok": True,
            "short_circuit_fn": jvp_mod.should_short_circuit_frames.__name__,
            "pyramid": jvp_mod.JevVisualPyramid.__name__,
            "dhash_fn": jvp_mod.compute_dhash_64.__name__,
            "threshold": threshold,
        }
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"cul check-frames ok={payload['ok']}")
    return 0


def cmd_cul_compare(args: argparse.Namespace) -> int:
    jvp_mod = _import_fractalpus_module("cul.jev_vision_pyramid")
    frame_a = getattr(args, "frame_a", None)
    frame_b = getattr(args, "frame_b", None)
    threshold = int(getattr(args, "threshold", 4))
    if frame_a and frame_b:
        for candidate in (frame_a, frame_b):
            if not Path(candidate).is_file():
                return _emit_cul_frame_io_error(
                    args,
                    "compare",
                    candidate,
                    FileNotFoundError(2, "No such file or directory", str(candidate)),
                )
        try:
            dhash_a = jvp_mod.compute_dhash_64(Path(frame_a))
            dhash_b = jvp_mod.compute_dhash_64(Path(frame_b))
            hamming = jvp_mod.dhash_hamming_distance(dhash_a, dhash_b)
            short_circuit, reason, _meta = jvp_mod.should_short_circuit_frames(
                Path(frame_a),
                Path(frame_b),
                dhash_max_hamming=threshold,
            )
        except OSError as exc:
            return _emit_cul_frame_io_error(args, "compare", frame_a, exc)
        payload: dict[str, Any] = {
            "ok": True,
            "frame_a": str(frame_a),
            "frame_b": str(frame_b),
            "dhash_a": dhash_a,
            "dhash_b": dhash_b,
            "hamming_distance": hamming,
            "short_circuit": short_circuit,
            "reason": reason,
        }
    else:
        payload = {
            "ok": True,
            "dhash_fn": jvp_mod.compute_dhash_64.__name__,
            "hamming_fn": jvp_mod.dhash_hamming_distance.__name__,
            "short_circuit_fn": jvp_mod.should_short_circuit_frames.__name__,
            "threshold": threshold,
        }
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"cul compare ok={payload['ok']}")
    return 0


def cmd_cul_digest(args: argparse.Namespace) -> int:
    tv_mod = _import_fractalpus_module("cul.trace_validator")
    dt_mod = _import_fractalpus_module("cul.defect_ticket")
    trace_path = getattr(args, "trace", None)
    if trace_path:
        path = Path(trace_path)
        if not path.is_file():
            payload: dict[str, Any] = {"ok": False, "error": f"trace file not found: {path}"}
            print(json.dumps(payload, indent=2) if getattr(args, "json", False) else payload["error"])
            return 1
        validation = tv_mod.validate_trace_v1(path.read_text(encoding="utf-8"))
        payload = {
            "ok": bool(validation.get("ok", False)),
            "trace": str(path),
            "validation": validation,
        }
    else:
        payload = {
            "ok": True,
            "validator_fn": tv_mod.validate_trace_v1.__name__,
            "serializer_fn": tv_mod.serialize_trace_v1.__name__,
            "ticket_validator_fn": dt_mod.validate_defect_ticket.__name__,
            "detect_fn": dt_mod.detect_all_defect_classes.__name__,
        }
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else f"cul digest ok={payload['ok']}")
    return 0 if payload.get("ok", False) else 1


def cmd_specialization_propose(args: argparse.Namespace) -> int:
    mod = _load_script_module("role_overlay")
    if mod is None:
        print(json.dumps({"ok": False, "error": "scripts/role_overlay.py is unavailable"}), file=sys.stderr)
        return 1
    payload = {
        "ok": True,
        "overlay": getattr(mod, "RoleOverlay", type(None)).__name__,
        "firewall": getattr(mod, "RoleBoundaryFirewall", type(None)).__name__,
        "validate_fn": "validate_overlay" if callable(getattr(mod, "validate_overlay", None)) else "",
        "compose_fn": "compose_overlay" if callable(getattr(mod, "compose_overlay", None)) else "",
    }
    print(json.dumps(payload, indent=2) if getattr(args, "json", False) else f"specialization propose ready overlay={payload['overlay']}")
    return 0


def cmd_specialization_eval(args: argparse.Namespace) -> int:
    return _dispatch_script_main(
        "specialization_eval_arena",
        list(getattr(args, "spec_args", []) or []),
        prog_label="fractalpus specialization eval",
        pass_argv=True,
    )


def _load_peer_reviewer_module() -> Any | None:
    return _load_script_module("peer_reviewer", plugin_root=find_plugin_root())


def cmd_peer_review_enable(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    mod = _load_peer_reviewer_module()
    if mod is None or not callable(getattr(mod, "set_peer_reviewer_enabled", None)):
        payload = {"ok": False, "error": "peer_reviewer module is not available"}
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2))
        else:
            print(payload["error"], file=sys.stderr)
        return 1
    result = mod.set_peer_reviewer_enabled(
        repo_dir,
        args.provider,
        True,
        model=args.model,
        effort=args.effort,
    )
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        print(f"Enabled peer reviewer '{args.provider}' in {repo_dir}")
    return 0 if result.get("ok", True) else 1


def cmd_peer_review_disable(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    mod = _load_peer_reviewer_module()
    if mod is None or not callable(getattr(mod, "set_peer_reviewer_enabled", None)):
        payload = {"ok": False, "error": "peer_reviewer module is not available"}
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2))
        else:
            print(payload["error"], file=sys.stderr)
        return 1
    result = mod.set_peer_reviewer_enabled(repo_dir, args.provider, False)
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        print(f"Disabled peer reviewer '{args.provider}' in {repo_dir}")
    return 0 if result.get("ok", True) else 1


def cmd_peer_review_status(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    mod = _load_peer_reviewer_module()
    if mod is None or not callable(getattr(mod, "detect_peer_reviewers", None)):
        payload = {"ok": False, "error": "peer_reviewer module is not available"}
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2))
        else:
            print(payload["error"], file=sys.stderr)
        return 1
    result = mod.detect_peer_reviewers(cwd=repo_dir)
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        providers = result.get("providers") or {}
        for name, info in providers.items():
            if isinstance(info, dict):
                print(f"{name:12s} enabled={bool(info.get('enabled'))} available={bool(info.get('available'))}")
    return 0


def cmd_peer_review_run(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    mod = _load_peer_reviewer_module()
    if mod is None or not callable(getattr(mod, "run_peer_review", None)):
        payload = {"ok": False, "error": "peer_reviewer module is not available"}
        if getattr(args, "json", False):
            print(json.dumps(payload, indent=2))
        else:
            print(payload["error"], file=sys.stderr)
        return 1
    result = mod.run_peer_review(
        cwd=repo_dir,
        provider=args.provider,
        model=args.model,
        effort=args.effort,
        scope=args.scope,
        prompt=args.prompt,
        pr=args.pr,
        base=args.base,
        force=bool(args.force),
        dry_run=bool(args.dry_run),
    )
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        summary = result.get("summary") or result.get("output") or result.get("error") or ""
        if summary:
            print(summary)
    return 0 if result.get("ok", True) else 1


def cmd_discover(args: argparse.Namespace) -> int:
    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    plugin_root = find_plugin_root()
    _cap_mod = _import_fractalpus_module("capability_discovery", root=plugin_root)
    analyze_primitive_gaps = _cap_mod.analyze_primitive_gaps
    export_harness_bridges = _cap_mod.export_harness_bridges
    probe_environment = _cap_mod.probe_environment

    if args.export_bridges:
        harnesses = (
            [h.strip() for h in args.harnesses.split(",") if h.strip()]
            if args.harnesses
            else None
        )
        result = export_harness_bridges(
            repo_dir,
            harnesses=harnesses,
            dry_run=bool(args.dry_run),
            check=bool(args.check),
        )
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"Cross-harness bridge export ({result['mode']}): ok={result['ok']}")
            for action in result.get("actions") or []:
                print(f"  {action['harness']:10s} {action['path']:35s} {action['status']}")
        return int(result.get("exit_code", 0))

    env_probe = probe_environment(repo_dir)
    gaps = analyze_primitive_gaps(repo_dir, env_probe=env_probe)
    payload = {"environment": env_probe, "gaps": gaps}
    out_path = getattr(args, "out", None)
    if args.json:
        _emit_output(payload, out_path)
    else:
        lines = [
            f"Fractalpus discovery for {env_probe['repo_name']}:",
            f"  harnesses : {', '.join(env_probe['detected_harnesses']) or '(none)'}",
            f"  toolchains: {', '.join(env_probe['available_toolchains']) or '(none)'}",
            f"  languages : {', '.join(env_probe['repo_signals']['languages']) or '(none)'}",
            "Primitive gaps:",
        ]
        for g in gaps:
            lines.append(f"  [{g['priority'].upper()}] {g['primitive']:22s} ({g['status']}) -> {g['recommended_command']}")
        _emit_output("\n".join(lines), out_path)
    return 0


def _load_autonomic_bootstrap() -> Any:
    existing_pkg = sys.modules.get("fractalpus.cul.autonomic_bootstrap")
    if existing_pkg is not None:
        return existing_pkg
    existing = sys.modules.get("_gh4_autonomic_bootstrap")
    if existing is not None:
        return existing
    for root_cand in (find_plugin_root(), Path(__file__).resolve().parent.parent):
        mod_path = root_cand / "fractalpus" / "cul" / "autonomic_bootstrap.py"
        if mod_path.is_file():
            spec = importlib.util.spec_from_file_location("_gh4_autonomic_bootstrap", mod_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(spec.name, None)
                    continue
                return mod
    try:
        from fractalpus.cul import autonomic_bootstrap
        return autonomic_bootstrap
    except Exception:
        return None


def _hands_is_policy_paused_or_blocked(payload: dict[str, Any]) -> bool:
    if (
        bool(payload.get("kill_switch_engaged"))
        or bool(payload.get("paused_tier_b"))
        or bool(payload.get("requires_human_handoff"))
        or bool(payload.get("handoffs"))
    ):
        return True
    try:
        if int(payload.get("paused_tier_b_count") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    policy = payload.get("policy")
    if isinstance(policy, dict):
        if (
            bool(policy.get("kill_switch_engaged"))
            or bool(policy.get("requires_human_handoff"))
            or str(policy.get("tier") or "").upper() in ("BLOCKED", "TIER_B")
            or policy.get("allowed") is False
        ):
            return True
    return False


_HANDS_PATH_FIELDS = (
    "persistent_profile_dir",
    "attach_launch_hint",
    "launch_shortcut",
    "cul_cli_path",
    "culd_path",
    "binary_path",
    "kill_switch_path",
)


def _sanitize_hands_mapping(mapping: dict[str, Any], mask_fn: Any, redact_ws_fn: Any) -> dict[str, Any]:
    out = dict(mapping)
    for key in _HANDS_PATH_FIELDS:
        if key in out and isinstance(out[key], str) and out[key]:
            out[key] = mask_fn(out[key])
    if "ws_debugger_url" in out and isinstance(out["ws_debugger_url"], str) and out["ws_debugger_url"]:
        out["ws_debugger_url"] = redact_ws_fn(out["ws_debugger_url"])
    return out


def _sanitize_hands_payload(payload: dict[str, Any], ab: Any) -> dict[str, Any]:
    mask_fn = getattr(ab, "mask_home_path", None)
    redact_ws_fn = getattr(ab, "redact_ws_debugger_url", None)
    if not callable(mask_fn) or not callable(redact_ws_fn):
        return payload
    out = _sanitize_hands_mapping(payload, mask_fn, redact_ws_fn)
    for nested_key in ("desktop", "browser", "authority"):
        nested = out.get(nested_key)
        if isinstance(nested, dict):
            out[nested_key] = _sanitize_hands_mapping(nested, mask_fn, redact_ws_fn)
    return out


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer (>= 1), got {value}")
    return value


def _hands_exit_code(subcmd: str, payload: dict[str, Any]) -> int:
    if subcmd in ("status", "policy", "attach"):
        return 0
    if payload.get("ok"):
        return 0
    if _hands_is_policy_paused_or_blocked(payload):
        return 2
    return 1


def _format_hands_human(subcmd: str, payload: dict[str, Any]) -> str:
    lines: list[str] = []

    if subcmd == "status":
        hint = payload.get("readiness_hint") or payload.get("hint") or payload.get("summary")
        is_ready = payload.get("ready")
        if is_ready is None:
            is_ready = payload.get("ok")
        lines.append(f"Ghost Hands Status: {hint if hint is not None else ('ready' if is_ready else 'check readiness')}")

        desktop = payload.get("desktop")
        if not isinstance(desktop, dict):
            desktop = payload.get("universal_desktop")
        if not isinstance(desktop, dict):
            desktop = {}
        raw_tiers = desktop.get("tiers")

        cul_cli_avail = desktop.get("cul_cli_available")
        cul_cli_path = desktop.get("cul_cli_path")
        if cul_cli_avail is not None:
            cul_cli_str = f"{bool(cul_cli_avail)} ({cul_cli_path})" if cul_cli_path else str(bool(cul_cli_avail))
        else:
            cul_cli_str = str(desktop.get("cul_cli", payload.get("cul_cli", "unknown")))

        culd_avail = desktop.get("culd_available")
        culd_path = desktop.get("culd_path")
        if culd_avail is not None:
            culd_str = f"{bool(culd_avail)} ({culd_path})" if culd_path else str(bool(culd_avail))
        else:
            culd_str = str(desktop.get("culd", payload.get("culd", "unknown")))

        native_backend = desktop.get("native_backend_available")
        if native_backend is None:
            native_backend = desktop.get("native_backend")
        if native_backend is None:
            native_backend = desktop.get("backend_available", payload.get("native_backend", "unknown"))

        lines.append("Universal Desktop Matrix:")
        lines.append(f"  platform           : {desktop.get('platform') or payload.get('platform') or 'unknown'}")
        lines.append(f"  cul_cli            : {cul_cli_str}")
        lines.append(f"  culd               : {culd_str}")
        lines.append(f"  native_backend     : {native_backend}")
        for tier_name in ("isolated_hdesk", "watchable_os_desktop", "foreground_copilot"):
            lookup_names = (tier_name, "watchable_vd") if tier_name == "watchable_os_desktop" else (tier_name,)
            if isinstance(raw_tiers, dict):
                tier_val = next((raw_tiers[n] for n in lookup_names if n in raw_tiers), desktop.get(tier_name, "unknown"))
            elif isinstance(raw_tiers, list):
                tier_val = "available" if any(n in raw_tiers for n in lookup_names) else "unavailable"
            else:
                tier_val = next((desktop[n] for n in lookup_names if n in desktop), "unknown")
            lines.append(f"  tier.{tier_name:20s}: {tier_val}")

        browser = payload.get("browser") if isinstance(payload.get("browser"), dict) else {}
        binary = browser.get("binary_path") or browser.get("binary_name") or "none"
        cdp_live = bool(browser.get("cdp_live", payload.get("cdp_live", False)))
        cdp_endpoint = (
            browser.get("cdp_endpoint")
            or browser.get("endpoint")
            or (
                f"{browser.get('cdp_host') or browser.get('host')}:{browser.get('cdp_port') or browser.get('port')}"
                if (browser.get("cdp_host") or browser.get("host")) and (browser.get("cdp_port") or browser.get("port"))
                else "none"
            )
        )
        lines.append("Dual-Mode Real Browser:")
        lines.append(f"  binary             : {binary}")
        lines.append(f"  cdp_endpoint       : {cdp_endpoint} (live={cdp_live})")
        if browser.get("persistent_profile_dir"):
            lines.append(f"  profile_dir        : {browser['persistent_profile_dir']}")
        if browser.get("attach_launch_hint"):
            lines.append(f"  attach_launch_hint : {browser['attach_launch_hint']}")

        modules = payload.get("modules") if isinstance(payload.get("modules"), dict) else {}
        lines.append("Ghost Hands Modules:")
        if modules:
            for mod_name, mod_state in modules.items():
                lines.append(f"  {mod_name:20s}: {mod_state}")
        else:
            lines.append("  (none reported)")

        authority = payload.get("authority") if isinstance(payload.get("authority"), dict) else {}
        lines.append("Kill-Switch & Tier A/B Policy:")
        if authority:
            for k, v in authority.items():
                lines.append(f"  {k:20s}: {v}")
        else:
            lines.append(f"  kill_switch_engaged : {bool(payload.get('kill_switch_engaged', False))}")

        probe_ms = payload.get("probe_ms")
        from_cache = payload.get("from_cache")
        timing_parts: list[str] = []
        if probe_ms is not None:
            timing_parts.append(f"probe_ms={probe_ms}")
        if from_cache is not None:
            timing_parts.append(f"from_cache={bool(from_cache)}")
        if timing_parts:
            lines.append("Timing: " + " ".join(timing_parts))
        return "\n".join(lines)

    if subcmd == "attach":
        cdp_live = bool(payload.get("cdp_live"))
        if cdp_live:
            endpoint = (
                payload.get("cdp_endpoint")
                or payload.get("endpoint")
                or (
                    f"{payload.get('host')}:{payload.get('port')}"
                    if payload.get("host") and payload.get("port")
                    else "unknown"
                )
            )
            lines.append(f"Live CDP endpoint discovered: {endpoint}")
            if payload.get("browser_version"):
                lines.append(f"  browser_version : {payload['browser_version']}")
            if payload.get("ws_debugger_url"):
                lines.append(f"  ws_debugger_url : {payload['ws_debugger_url']}")
        else:
            shortcut = payload.get("launch_shortcut") or payload.get("attach_launch_hint") or ""
            lines.append("No live Chrome/Edge CDP endpoint detected.")
            if shortcut:
                lines.append(f"Launch: {shortcut}")
            endpoint = payload.get("cdp_endpoint") or payload.get("endpoint")
            if endpoint:
                lines.append(f"  cdp_endpoint : {endpoint}")
            host = payload.get("host")
            port = payload.get("port")
            if host or port:
                lines.append(f"  target   : {host or '127.0.0.1'}:{port or 9222}")
            if payload.get("guidance"):
                lines.append(f"  guidance : {payload['guidance']}")
        return "\n".join(lines)

    if subcmd == "policy":
        lines.append(f"Policy tier={payload.get('tier', 'unknown')} allowed={payload.get('allowed', 'unknown')}")
        lines.append(f"  requires_human_handoff : {bool(payload.get('requires_human_handoff', False))}")
        lines.append(f"  rule_id                : {payload.get('rule_id', '')}")
        lines.append(f"  reason                 : {payload.get('reason', '')}")
        if payload.get("handoff_hint"):
            lines.append(f"  handoff_hint           : {payload['handoff_hint']}")
        return "\n".join(lines)

    header_parts = [f"hands {subcmd}: ok={bool(payload.get('ok'))}"]
    for key in ("surface", "tier", "desktop_tier", "app", "goal", "mode", "backend"):
        val = (payload.get("resolved_surface") or payload.get("surface")) if key == "surface" else payload.get(key)
        if val not in (None, ""):
            header_parts.append(f"{key}={val}")
    lines.append(" ".join(header_parts))

    policy = payload.get("policy") if isinstance(payload.get("policy"), dict) else None
    if policy is not None:
        p_tier = policy.get("tier", "unknown")
        p_allowed = policy.get("allowed", "unknown")
        p_handoff = bool(policy.get("requires_human_handoff", False))
        lines.append(f"  policy  : tier={p_tier} allowed={p_allowed} requires_human_handoff={p_handoff}")
    if payload.get("kill_switch_engaged"):
        lines.append("  kill_switch_engaged: True")
    paused_count = payload.get("paused_tier_b_count")
    if paused_count:
        lines.append(f"  paused_tier_b_count: {paused_count}")
    elif payload.get("paused_tier_b"):
        lines.append(f"  paused_tier_b      : {payload['paused_tier_b']}")
    handoffs = payload.get("handoffs")
    if isinstance(handoffs, list) and handoffs:
        lines.append(f"  handoffs ({len(handoffs)}):")
        for item in handoffs:
            lines.append(f"    - {item}")
    elif handoffs:
        lines.append(f"  handoffs: {handoffs}")

    if subcmd == "windows":
        windows = payload.get("windows")
        if isinstance(windows, list):
            lines.append(f"  windows ({len(windows)}):")
            for win in windows:
                if isinstance(win, dict):
                    hwnd = win.get("hwnd", "")
                    title = win.get("title") or win.get("name") or ""
                    proc = win.get("app") or win.get("process") or win.get("class_name") or ""
                    parts = [p for p in (str(hwnd) if hwnd != "" else "", str(proc), str(title)) if p]
                    lines.append("    - " + " | ".join(parts))
                else:
                    lines.append(f"    - {win}")

    if subcmd == "capture":
        if payload.get("captured") is not None:
            lines.append(f"  captured : {payload['captured']}")
        if payload.get("out_path"):
            lines.append(f"  out_path : {payload['out_path']}")

    if payload.get("guidance"):
        lines.append(f"  guidance : {payload['guidance']}")
    if payload.get("error"):
        lines.append(f"  error    : {payload['error']}")
    return "\n".join(lines)


def cmd_hands(args: argparse.Namespace) -> int:
    subcmd = str(getattr(args, "hands_command", "") or "")
    ab = _load_autonomic_bootstrap()
    if ab is None:
        err = {
            "ok": False,
            "error": "autonomic_bootstrap_unavailable",
            "message": "fractalpus.cul.autonomic_bootstrap is unavailable",
        }
        if getattr(args, "json", False):
            print(json.dumps(err, indent=2))
        else:
            print(err["message"], file=sys.stderr)
        return 1

    if subcmd == "status":
        payload = ab.probe_ghost_hands_readiness(
            repo_root=args.repo,
            use_cache=not args.no_cache,
            cdp_host=args.host,
            cdp_port=args.port,
            probe_cdp_socket=not args.no_cdp_probe,
        )
    elif subcmd == "desktop":
        payload = ab.dispatch_hands_desktop(
            app=args.app,
            actions=args.action or None,
            desktop_tier=args.tier,
            repo_root=args.repo,
            dry_run=args.dry_run,
            copilot_armed=args.copilot_armed,
        )
    elif subcmd == "act":
        payload = ab.dispatch_hands_act(
            goal=args.goal,
            surface=args.surface,
            app=args.app,
            urls=args.urls,
            desktop_tier=args.tier,
            mode=args.mode,
            max_tabs=args.max_tabs,
            repo_root=args.repo,
            dry_run=args.dry_run,
            copilot_armed=args.copilot_armed,
        )
    elif subcmd == "windows":
        payload = ab.discover_desktop_windows(
            repo_root=args.repo,
            desktop_tier=args.tier,
            query=args.query,
        )
    elif subcmd == "capture":
        payload = ab.capture_desktop_surface(
            repo_root=args.repo,
            app=args.app,
            hwnd=args.hwnd,
            desktop_tier=args.tier,
            out_path=args.out,
        )
    elif subcmd == "browse":
        payload = ab.dispatch_hands_browse(
            urls=args.urls,
            query=args.query,
            max_tabs=args.max_tabs,
            mode=args.mode,
            repo_root=args.repo,
            dry_run=args.dry_run,
        )
    elif subcmd == "attach":
        payload = ab.dispatch_hands_attach(
            port=args.port,
            host=args.host,
            repo_root=args.repo,
        )
    elif subcmd == "policy":
        payload = ab.evaluate_hands_policy(
            action=args.action,
            target=args.target,
            surface=args.surface,
            desktop_tier=args.tier,
            repo_root=args.repo,
            context={"copilot_armed": bool(args.copilot_armed)},
        )
    else:
        payload = {"ok": False, "error": f"unknown_hands_command: {subcmd}"}

    if not isinstance(payload, dict):
        payload = {"ok": False, "result": payload}
    else:
        payload = _sanitize_hands_payload(payload, ab)

    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(_format_hands_human(subcmd, payload))
    return _hands_exit_code(subcmd, payload)


_HANDS_TIER_CHOICES = [
    "isolated_hdesk",
    "watchable_os_desktop",
    "watchable_vd",
    "foreground_copilot",
]
_HANDS_MODE_CHOICES = [
    "persistent_profile",
    "attach_user",
    "auto_dual",
    "persistent",
    "persistent_swarm",
    "swarm",
    "attach",
    "auto",
]


def _register_hands_subparser(subparsers: argparse._SubParsersAction[Any]) -> None:
    p_hands = subparsers.add_parser(
        "hands",
        help=(
            "Universal Ghost Hands actuation: ANY native OS desktop app/GUI "
            "(mouse+keyboard across Isolated HDESKs, Virtual Desktops 2..N, Co-Pilot) "
            "+ parallel real browsers."
        ),
    )
    hands_sub = p_hands.add_subparsers(dest="hands_command", required=True)

    p_hands_status = hands_sub.add_parser("status", help="Probe universal desktop and browser Ghost Hands readiness.")
    p_hands_status.add_argument("--repo", default=".")
    p_hands_status.add_argument("--port", type=int, default=9222)
    p_hands_status.add_argument("--host", default="127.0.0.1")
    p_hands_status.add_argument("--no-cache", action="store_true")
    p_hands_status.add_argument("--no-cdp-probe", action="store_true")
    p_hands_status.add_argument("--json", action="store_true")
    p_hands_status.set_defaults(func=cmd_hands)

    p_hands_desktop = hands_sub.add_parser("desktop", help="Actuate any native OS desktop application.")
    p_hands_desktop.add_argument("--app", required=True)
    p_hands_desktop.add_argument("--action", action="append", default=[])
    p_hands_desktop.add_argument(
        "--tier",
        choices=_HANDS_TIER_CHOICES,
        default="isolated_hdesk",
    )
    p_hands_desktop.add_argument("--copilot-armed", action="store_true")
    p_hands_desktop.add_argument("--dry-run", action="store_true")
    p_hands_desktop.add_argument("--repo", default=".")
    p_hands_desktop.add_argument("--json", action="store_true")
    p_hands_desktop.set_defaults(func=cmd_hands)

    p_hands_act = hands_sub.add_parser("act", help="Dispatch a universal Ghost Hands goal across desktop or browser.")
    p_hands_act.add_argument("--goal", required=True)
    p_hands_act.add_argument("--surface", choices=["auto", "desktop", "browser"], default="auto")
    p_hands_act.add_argument("--app", default="")
    p_hands_act.add_argument("--urls", nargs="+", default=None)
    p_hands_act.add_argument(
        "--tier",
        choices=_HANDS_TIER_CHOICES,
        default="isolated_hdesk",
    )
    p_hands_act.add_argument("--mode", choices=_HANDS_MODE_CHOICES, default="persistent_profile")
    p_hands_act.add_argument("--max-tabs", type=_positive_int, default=None)
    p_hands_act.add_argument("--copilot-armed", action="store_true")
    p_hands_act.add_argument("--dry-run", action="store_true")
    p_hands_act.add_argument("--repo", default=".")
    p_hands_act.add_argument("--json", action="store_true")
    p_hands_act.set_defaults(func=cmd_hands)

    p_hands_windows = hands_sub.add_parser("windows", help="Discover native desktop windows.")
    p_hands_windows.add_argument(
        "--tier",
        choices=_HANDS_TIER_CHOICES,
        default="isolated_hdesk",
    )
    p_hands_windows.add_argument("--query", default="")
    p_hands_windows.add_argument("--repo", default=".")
    p_hands_windows.add_argument("--json", action="store_true")
    p_hands_windows.set_defaults(func=cmd_hands)

    p_hands_capture = hands_sub.add_parser("capture", help="Capture a native desktop surface.")
    p_hands_capture.add_argument("--app", default="")
    p_hands_capture.add_argument("--hwnd", default="")
    p_hands_capture.add_argument(
        "--tier",
        choices=_HANDS_TIER_CHOICES,
        default="isolated_hdesk",
    )
    p_hands_capture.add_argument("--out", default="")
    p_hands_capture.add_argument("--repo", default=".")
    p_hands_capture.add_argument("--json", action="store_true")
    p_hands_capture.set_defaults(func=cmd_hands)

    p_hands_browse = hands_sub.add_parser("browse", help="Dispatch parallel real browser navigation.")
    p_hands_browse.add_argument("--urls", nargs="+", default=None)
    p_hands_browse.add_argument("--query", default="")
    p_hands_browse.add_argument("--max-tabs", type=_positive_int, default=None)
    p_hands_browse.add_argument("--mode", choices=_HANDS_MODE_CHOICES, default="persistent_profile")
    p_hands_browse.add_argument("--dry-run", action="store_true")
    p_hands_browse.add_argument("--repo", default=".")
    p_hands_browse.add_argument("--json", action="store_true")
    p_hands_browse.set_defaults(func=cmd_hands)

    p_hands_attach = hands_sub.add_parser("attach", help="Discover or show launch shortcut for live CDP browser attach.")
    p_hands_attach.add_argument("--port", type=int, default=9222)
    p_hands_attach.add_argument("--host", default="127.0.0.1")
    p_hands_attach.add_argument("--repo", default=".")
    p_hands_attach.add_argument("--json", action="store_true")
    p_hands_attach.set_defaults(func=cmd_hands)

    p_hands_policy = hands_sub.add_parser("policy", help="Evaluate Ghost Hands Tier A/B and kill-switch policy.")
    p_hands_policy.add_argument("--action", required=True)
    p_hands_policy.add_argument("--target", default="")
    p_hands_policy.add_argument("--surface", choices=["universal", "desktop", "browser"], default="universal")
    p_hands_policy.add_argument(
        "--tier",
        choices=_HANDS_TIER_CHOICES,
        default="isolated_hdesk",
    )
    p_hands_policy.add_argument("--copilot-armed", action="store_true")
    p_hands_policy.add_argument("--repo", default=".")
    p_hands_policy.add_argument("--json", action="store_true")
    p_hands_policy.set_defaults(func=cmd_hands)


def main(argv: list[str] | None = None) -> int:
    try:
        from fractalpus.commands._shared import set_cli_module

        set_cli_module(sys.modules[__name__])
    except ImportError:
        pass
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "init-org":
        raw_argv[0] = "init"
    if raw_argv:
        try:
            from fractalpus.commands import dispatch_passthrough as _cell_dispatch_passthrough
        except ImportError:
            _cell_dispatch_passthrough = None
        if _cell_dispatch_passthrough is not None:
            _cell_rc = _cell_dispatch_passthrough(raw_argv[0], raw_argv[1:])
            if _cell_rc is not None:
                return int(_cell_rc)
    if raw_argv and raw_argv[0] in _PASSTHROUGH_DISPATCH:
        return _PASSTHROUGH_DISPATCH[raw_argv[0]](raw_argv[1:])
    if len(raw_argv) >= 2 and raw_argv[0] == "script" and not raw_argv[1].startswith("-"):
        return cmd_script(argparse.Namespace(script_command=raw_argv[1], script_args=raw_argv[2:]))
    if len(raw_argv) >= 2 and raw_argv[0] == "jev" and raw_argv[1] == "receipts":
        return cmd_jev_receipts(argparse.Namespace(receipts_args=raw_argv[2:]))
    if len(raw_argv) >= 2 and raw_argv[0] == "scar" and raw_argv[1] == "triage":
        return cmd_scar_triage(argparse.Namespace(scar_args=raw_argv[2:]))
    if len(raw_argv) >= 2 and raw_argv[0] == "scar" and raw_argv[1] == "draft-repro":
        return cmd_scar_draft_repro(argparse.Namespace(scar_args=raw_argv[2:]))
    if len(raw_argv) >= 2 and raw_argv[0] == "ci" and raw_argv[1] == "local":
        return cmd_ci_local_sub(argparse.Namespace(ci_args=raw_argv[2:]))
    if len(raw_argv) >= 2 and raw_argv[0] == "ci" and raw_argv[1] == "graph":
        return cmd_ci_graph(argparse.Namespace(ci_args=raw_argv[2:]))
    if len(raw_argv) >= 2 and raw_argv[0] == "specialization" and raw_argv[1] == "eval":
        return cmd_specialization_eval(argparse.Namespace(spec_args=raw_argv[2:]))
    if len(raw_argv) >= 2 and raw_argv[0] == "cul" and raw_argv[1] == "web-rag":
        return cmd_cul_web_rag(argparse.Namespace(cul_extra_args=raw_argv[2:]))
    if len(raw_argv) >= 2 and raw_argv[0] == "cul" and raw_argv[1] == "scout":
        return cmd_cul_scout(argparse.Namespace(cul_extra_args=raw_argv[2:]))
    if len(raw_argv) >= 2 and raw_argv[0] == "cul" and raw_argv[1] == "multitab":
        return cmd_cul_multitab(argparse.Namespace(cul_extra_args=raw_argv[2:]))
    if raw_argv and raw_argv[0] == "rsi":
        return cmd_rsi(argparse.Namespace(rsi_args=raw_argv[1:]))
    if raw_argv and raw_argv[0] == "status" and "-h" not in raw_argv[1:] and "--help" not in raw_argv[1:]:
        p_fast = argparse.ArgumentParser(prog="fractalpus status", add_help=False)
        p_fast.add_argument("--repo", default=None)
        p_fast.add_argument("--plugins-dir", default=None)
        p_fast.add_argument("--json", action="store_true")
        return int(cmd_status(p_fast.parse_args(raw_argv[1:])))
    if raw_argv and raw_argv[0] == "capabilities" and "-h" not in raw_argv[1:] and "--help" not in raw_argv[1:]:
        p_fast = argparse.ArgumentParser(prog="fractalpus capabilities", add_help=False)
        p_fast.add_argument("--repo", default=".")
        p_fast.add_argument("--verify-live", dest="verify_live", action="store_true")
        p_fast.add_argument("--live-network", "--include-network", dest="live_network", action="store_true")
        p_fast.add_argument("--json", action="store_true")
        p_fast.add_argument("--out", default="")
        return int(cmd_capabilities(p_fast.parse_args(raw_argv[1:])))
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    return int(args.func(args))


def __getattr__(name: str) -> Any:
    """PEP 562 lazy module attributes so callers/tests can access cli.urllib without eager import cost."""
    if name == "urllib":
        import urllib
        import urllib.error
        import urllib.parse
        import urllib.request

        globals()["urllib"] = urllib
        return urllib
    if name == "hashlib":
        import hashlib

        globals()["hashlib"] = hashlib
        return hashlib
    if name == "hmac":
        import hmac

        globals()["hmac"] = hmac
        return hmac
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    raise SystemExit(main())
