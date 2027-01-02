"""Single-source-of-truth configuration loader for Fractalpus (pure Python stdlib).

Merge precedence (lowest -> highest):
  1. Plugin default `<PLUGIN_ROOT>/fractalpus.config.json`
  2. Optional user override (XDG) `~/.config/fractalpus/config.json`
  3. Optional user override (home shorthand) `~/.fractalpus/config.json`
     (`$FRACTALPUS_USER_CONFIG` overrides both XDG and home shorthand when set)
  4. Optional per-repo committed config: `<repo>/.ops/ORG_CONFIG.json` (legacy compat)
     then `<repo>/.ops/fractalpus.json`
  5. Optional machine-local gitignored repo override: `<repo>/.ops/fractalpus.local.json`
     (highest repo file layer; ideal for local drive-specific `paths.worktree_root`,
     `paths.ops_runtime_dir`, `paths.shifts_dir`, and `antigravity_project_id` while
     keeping `.ops/fractalpus.json` portable and safe to commit in public repos)
  6. Optional explicit JSON file via `$FRACTALPUS_CONFIG` (or `explicit_config_path`)
  7. Environment variable overrides (`FRACTALPUS_MODEL_*`, `FRACTALPUS_BANNED_MODELS`,
     `FRACTALPUS_BANNED_MODELS_MODE`, `FRACTALPUS_UNBAN_MODELS`,
     `FRACTALPUS_WORKTREE_ROOT`, `FRACTALPUS_OPS_RUNTIME_DIR`, `FRACTALPUS_CURRENT_STATE_PATH`,
     `FRACTALPUS_SHIFTS_DIR`, `FRACTALPUS_GITHUB_REPO`, `ANTIGRAVITY_PROJECT_ID`)
"""
from __future__ import annotations

import copy
import datetime
import importlib.util
import json
import math
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        import importlib.util as _importlib_util

        loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        spec = _importlib_util.spec_from_file_location("_sibling_loader", str(loader_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        module = _importlib_util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return module


try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _load_sibling_loader().try_load_sibling_module(
            "summary_emitter",
            base_dir=Path(__file__).resolve().parent,
        )
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: Any, stream: Any = None) -> None:
                (stream or sys.stdout).write(json.dumps(payload, separators=(",", ":")) + "\n")

LOCAL_CONFIG_FILENAME: str = "fractalpus.local.json"
REPO_CONFIG_FILENAMES: tuple[str, ...] = (
    "ORG_CONFIG.json",
    "fractalpus.json",
    LOCAL_CONFIG_FILENAME,
)
_TEMPLATE_TOKEN_RE = re.compile(r"\{\{([A-Z0-9_]+)\}\}")

MODEL_SLUG_ORCHESTRATOR_CARBON: str = "Orchestrator (Carbon)"
MODEL_SLUG_ORCHESTRATOR_NEON: str = "Orchestrator (Neon)"
MODEL_SLUG_GEMINI_4_CARBON_HIGH: str = "gemini-4-carbon-high"
MODEL_SLUG_GEMINI_4_NEON_XHIGH: str = "gemini-4-neon-xhigh"
MODEL_SLUG_GEMINI_4_NEON_HIGH: str = "gemini-4-neon-high"
MODEL_SLUG_GEMINI_HELIUM_LOW: str = "gemini-helium-low"
MODEL_SLUG_GEMINI_HELIUM_MEDIUM: str = "gemini-helium-medium"
MODEL_SLUG_GPT_6_3_ASTRA: str = "gpt-6.3-astra"
MODEL_SLUG_JEV_1_16_0: str = "jev-1.16.0"

CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)

# Empirically verified against ConversationService/CreateConversation:
# Antigravity selector display names ("Orchestrator (Carbon)", "Orchestrator (Neon)")
# and CLI aliases resolve to the exact wire slugs accepted by CreateConversation.
_BUILTIN_MODEL_ALIASES: dict[str, str] = {
    "orchestrator (carbon)": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator · carbon high": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator-carbon": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator-carbon-high": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator_carbon": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator_carbon_high": MODEL_SLUG_GEMINI_4_CARBON_HIGH,
    "orchestrator (neon)": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator · neon high": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator · neon xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator-neon": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator-neon-xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator_neon": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "orchestrator_neon_xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "gemini neon (xhigh)": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "gemini neon xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
    "gemini-neon-xhigh": MODEL_SLUG_GEMINI_4_NEON_XHIGH,
}


class ConfigError(ValueError):
    """Raised when a Fractalpus configuration file or value is invalid."""

DEFAULT_OPERATIONAL_CAPS: dict[str, int] = {
    "stall_seconds": 300,
    "reservation_ttl_seconds": 120,
    "unbranched_cmd_steps_limit": 25,
    "default_tool_spool_threshold_bytes": 65536,
}

# Minimal fallback ONLY if plugin fractalpus.config.json is deleted/unreadable.
_FALLBACK_DEFAULTS: dict[str, Any] = {
    "schema_version": "1.0",
    "org_name": "Fractalpus",
    "models": {
        "l0": "gemini-4-neon-xhigh",
        "l1": "gemini-helium-high",
        "l2": "gemini-helium-medium",
        "l3": "gemini-helium-medium",
        "l3_subagent": "gemini-helium-low",
        "worker": "gemini-helium-low",
        "subagent": "gemini-helium-low",
        "peer_sniper": "gpt-6.3-astra",
        "peer_sniper_effort": "high",
        "peer_sniper_enabled": False,
        "allowed_l0_models": [
            "gemini-4-neon-xhigh",
            "Gemini Neon (XHigh)",
            "Orchestrator (Neon)",
            "gemini-4-neon-high",
            "gemini-helium-medium",
        ],
        "allowed_child_models": [
            "gemini-4-neon-medium",
            "gemini-4-neon-low",
            "gemini-helium-high",
            "gemini-helium-medium",
            "gemini-helium-low",
        ],
        "allowed_peer_sniper_models": ["gpt-6.3-astra"],
        "aliases": {},
        "role_overrides": {},
    },
    "banned_models": {
        "mode": "merge",
        "universal_substrings": [],
        "child_only_substrings": [],
        "unban_substrings": [],
        "child_only_unban_substrings": [],
        "allow_overrides": [],
    },
    "shift_budgets": {
        "yellow_steps": 450,
        "red_steps": 700,
        "yellow_turns": 180,
        "red_turns": 280,
        "yellow_context_pct": 0.55,
        "red_context_pct": 0.70,
        "context_window_tokens": 1_000_000,
        "context_first_when_tokens_present": False,
        "yellow_age_hours": 1.5,
        "red_age_hours": 2.5,
        "yellow_transcript_mb": 1.2,
        "red_transcript_mb": 2.0,
        "pcp_rotation_compactions": 1,
        "red_compactions": 1,
        "max_pcp_chars": 32768,
        "max_single_pin_chars": 1600,
        "max_pins_block_chars": 6400,
        "max_current_chars": 16384,
    },
    "operational_caps": copy.deepcopy(DEFAULT_OPERATIONAL_CAPS),
    "paths": {
        "worktree_root": "",
        "ops_runtime_dir": "",
        "current_state_path": ".ops/CURRENT.md",
        "shifts_dir": "",
    },
    "privacy": {
        "airgap_mode": False,
    },
    "federated_tablets": {
        "export_enabled": False,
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
        "forbidden_path_patterns": [
            r"(?:^|[\\/])\.env(?:\.|$)",
            r"""(?:^|[\\/\s'"=])(?:id_rsa|id_ed25519|id_ecdsa|id_dsa)(?=$|[\s'";|&(){}])""",
            r"""(?:^|[\\/\s'"=(])(?!\$)[^\\/\s'"=()$]+\.(?:pem|key|p12|pfx)(?=$|[\s'";|&(){}])""",
            r"""(?:^|[\\/\s'"=])\.aws[\\/]credentials(?=$|[\s'";|&(){}])""",
            r"""(?:^|[\\/\s'"=])(?:application_default_credentials|credentials)\.json(?=$|[\s'";|&(){}])""",
        ],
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
            "L2": "org_bus:L3",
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
            "**/briefs/**",
            "**/implementation_plan.md",
            "**/walkthrough.md",
            "**/.gemini/antigravity/brain/**",
        ],
        "sniper_max_files": None,
        "max_parallel_l1": None,
        "max_parallel_l2_per_l1": None,
        "max_workers_per_l2": None,
        "max_parallel_l3_per_l2": None,
        "max_subagents_per_l3": None,
        "l2_direct_edit_soft_limit": 0,
        "l2_enforce_mode": "strict",
    },
    "adaptive_topology": {
        "direct_l1_cos_ops": True,
    },
    "antigravity_project_id": "",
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
        "default_model_tier": "l1",
        "allow_at_levels": ["L0", "L1", "L2", "L3"],
    },
    "supervisor": {
        "enabled": True,
        "stall_seconds": 420,
        "loop_threshold": 3,
        "max_restarts": 10,
        "restart_policy": "one_for_one",
        "auto_escalate_model": True,
    },
    "graveyard": {
        "enabled": True,
        "path": ".ops/graveyard.jsonl",
        "inject_max_scars": 32,
        "inject_max_chars": 16384,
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
        "mode": "active",
        "ledger_path": ".ops/routing_ledger.jsonl",
        "high_risk_threshold": 0.7,
        "min_samples_for_rec": 5,
    },
    "gears": {
        "eco": {"rank": 10},
        "cruise": {"rank": 20},
        "high": {"rank": 30},
        "overdrive": {"rank": 40},
    },
    "gear_state": {
        "auto_transmission": True,
        "default": "cruise",
        "active_gear": "cruise",
        "min_gear": "eco",
        "max_gear": "overdrive",
        "scopes": {},
    },
    "jev": {
        "enabled": True,
        "model": "jev-1.16.0",
        "spool_threshold_bytes": 4096,
        "live_hooks": {
            "tool_output_filter": False,
            "post_tool_use_filter": False,
            "done_audit": False,
            "merge_train_pr_gate": False,
            "pr_risk": False,
            "watch": False,
            "watch_ingest": False,
            "routing_bandit": False,
        },
        "budget": {
            "max_tiles_per_call": 16,
            "max_input_bytes": 131072,
            "timeout_s": 4.0,
            "max_retries": 1,
            "verify_order": True,
        },
        "fail_open": True,
        "allow_shared_cache": False,
    },
    "peer_reviewers": {
        "max_passes_per_pr": 1,
        "auto_leverage_when_enabled": True,
        "codex": {
            "enabled": False,
            "cli": "codex",
            "default_model": "gpt-5.3-codex",
            "effort": "auto",
        },
        "claude_code": {
            "enabled": False,
            "cli": "claude",
            "default_model": "claude-opus-4-6",
            "effort": "auto",
        },
    },
}


def _has_plugin_markers(path: Path) -> bool:
    return (path / "fractalpus.config.json").is_file() or (path / "pcp").is_dir()


def resolve_plugin_root(plugin_root: Path | None = None) -> Path:
    if plugin_root is not None:
        return Path(plugin_root)
    for env_key in ("FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        env_root = os.environ.get(env_key, "").strip()
        if env_root:
            p = Path(env_root)
            if _has_plugin_markers(p):
                return p
    source_root = Path(__file__).resolve().parent.parent
    if _has_plugin_markers(source_root):
        return source_root
    try:
        pkg_spec = importlib.util.find_spec("fractalpus")
    except (ImportError, ValueError):
        pkg_spec = None
    if pkg_spec is not None and pkg_spec.submodule_search_locations:
        for loc in pkg_spec.submodule_search_locations:
            bundled_root = Path(loc) / "_plugin_root"
            if _has_plugin_markers(bundled_root):
                return bundled_root
    wheel_share = Path(sys.prefix) / "share" / "fractalpus"
    if _has_plugin_markers(wheel_share):
        return wheel_share
    return source_root


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except OSError as exc:
        raise ConfigError(f"Failed to access config file '{path}': {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        return {}
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"Failed to read config file '{path}': {exc}") from exc
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Malformed JSON in config file '{path}': {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"Config file '{path}' must contain a JSON object, got {type(data).__name__}.")
    return data


def _extract_ban_list(raw: Any, field_name: str = "banned_models") -> list[str]:
    """Validate and normalize a ban substring list; never iterate characters of a string."""
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ConfigError(
            f"{field_name} must be a list of non-empty strings, got {type(raw).__name__}."
        )
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ConfigError(
                f"{field_name} entries must be strings, got {type(item).__name__}."
            )
        cleaned = item.strip().lower()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def _normalize_allow_overrides(
    raw: Any, field_name: str = "banned_models.allow_overrides"
) -> list[str] | dict[str, list[str]]:
    """Normalize `banned_models.allow_overrides` accepting both list[str] and dict[str, list[str]]."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        return _extract_ban_list(raw, field_name)
    if isinstance(raw, dict):
        out: dict[str, list[str]] = {}
        for k, v in raw.items():
            key = str(k).strip().lower()
            if not key:
                continue
            out[key] = _extract_ban_list(v, f"{field_name}.{k}")
        return out
    raise ConfigError(
        f"{field_name} must be a list of strings or an object mapping tiers to lists of strings, "
        f"got {type(raw).__name__}."
    )


def _normalize_banned_models(raw: Any) -> dict[str, Any]:
    """Normalize canonical dict or legacy list `banned_models` into canonical dict."""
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
            "universal_substrings": _extract_ban_list(raw, "banned_models"),
            "child_only_substrings": [],
            "unban_substrings": [],
            "child_only_unban_substrings": [],
            "allow_overrides": [],
        }
    if not isinstance(raw, dict):
        raise ConfigError(
            f"banned_models must be an object or list of strings, got {type(raw).__name__}."
        )
    raw_mode = raw.get("mode", "merge")
    if raw_mode is None:
        mode = "merge"
    elif isinstance(raw_mode, str):
        mode = raw_mode.strip().lower() or "merge"
    else:
        raise ConfigError(
            f"banned_models.mode must be 'merge' or 'replace', got {type(raw_mode).__name__}."
        )
    if mode not in ("merge", "replace"):
        raise ConfigError(
            f"banned_models.mode must be 'merge' or 'replace', got {mode!r}."
        )
    return {
        "mode": mode,
        "universal_substrings": _extract_ban_list(
            raw.get("universal_substrings"), "banned_models.universal_substrings"
        ),
        "child_only_substrings": _extract_ban_list(
            raw.get("child_only_substrings"), "banned_models.child_only_substrings"
        ),
        "unban_substrings": _extract_ban_list(
            raw.get("unban_substrings"), "banned_models.unban_substrings"
        ),
        "child_only_unban_substrings": _extract_ban_list(
            raw.get("child_only_unban_substrings"), "banned_models.child_only_unban_substrings"
        ),
        "allow_overrides": _normalize_allow_overrides(
            raw.get("allow_overrides"), "banned_models.allow_overrides"
        ),
    }


def _apply_banned_models_layer(base_raw: Any, override_raw: Any) -> dict[str, Any]:
    """Merge a higher-precedence `banned_models` layer onto `base_raw`."""
    norm_base = _normalize_banned_models(base_raw)
    norm_ov = _normalize_banned_models(override_raw)
    if norm_ov["mode"] == "replace":
        univ = list(norm_ov["universal_substrings"])
        child = list(norm_ov["child_only_substrings"])
        allow: list[str] | dict[str, list[str]] = copy.deepcopy(norm_ov["allow_overrides"])
    else:
        univ = _union_str_list(
            norm_base["universal_substrings"],
            norm_ov["universal_substrings"],
            "banned_models.universal_substrings",
        )
        child = _union_str_list(
            norm_base["child_only_substrings"],
            norm_ov["child_only_substrings"],
            "banned_models.child_only_substrings",
        )
        base_allow = norm_base["allow_overrides"]
        ov_allow = norm_ov["allow_overrides"]
        if isinstance(base_allow, dict) and isinstance(ov_allow, dict):
            allow_dict: dict[str, list[str]] = {k: list(v) for k, v in base_allow.items()}
            for k, v in ov_allow.items():
                allow_dict[k] = _union_str_list(
                    allow_dict.get(k, []), v, f"banned_models.allow_overrides.{k}"
                )
            allow = allow_dict
        elif isinstance(base_allow, dict) and isinstance(ov_allow, list):
            allow_dict = {k: list(v) for k, v in base_allow.items()}
            if ov_allow:
                allow_dict["*"] = _union_str_list(
                    allow_dict.get("*", []), ov_allow, "banned_models.allow_overrides.*"
                )
            allow = allow_dict
        elif isinstance(base_allow, list) and isinstance(ov_allow, dict):
            allow_dict = {k: list(v) for k, v in ov_allow.items()}
            if base_allow:
                allow_dict["*"] = _union_str_list(
                    allow_dict.get("*", []), base_allow, "banned_models.allow_overrides.*"
                )
            allow = allow_dict
        else:
            allow = _union_str_list(
                base_allow,
                ov_allow,
                "banned_models.allow_overrides",
            )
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


def _union_str_list(base: Any, extra: Any, field_name: str) -> list[str]:
    merged: list[str] = []
    for src in (base, extra):
        for item in _extract_ban_list(src, field_name):
            if item not in merged:
                merged.append(item)
    return merged


def _union_pattern_list(base: Any, extra: Any) -> list[str]:
    """Set-preserving union of nonblank regex pattern lists, preserving order and verbatim text."""
    merged: list[str] = []
    seen: set[str] = set()
    for src in (base, extra):
        if isinstance(src, (list, tuple)):
            for item in src:
                if isinstance(item, str) and item.strip():
                    if item not in seen:
                        seen.add(item)
                        merged.append(item)
    return merged


def _normalize_live_hooks_dict(d: dict[str, Any]) -> dict[str, Any]:
    return {str(hk).strip(): copy.deepcopy(hv) for hk, hv in d.items() if str(hk).strip()}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if k == "banned_models":
            if v is None:
                # Never allow null higher-precedence layer to wipe inherited bans.
                continue
            out["banned_models"] = _apply_banned_models_layer(out.get("banned_models"), v)
        elif k == "safety_rails":
            if not isinstance(v, dict):
                # Never allow null or malformed non-dict higher-precedence layer
                # to wipe inherited safety rails / Bucket-A forbidden path patterns.
                continue
            if isinstance(out.get(k), dict):
                base_patterns = out[k].get("forbidden_path_patterns")
                merged_sr = _deep_merge(out[k], v)
                if "forbidden_path_patterns" in v or base_patterns is not None:
                    merged_sr["forbidden_path_patterns"] = _union_pattern_list(
                        base_patterns,
                        v.get("forbidden_path_patterns"),
                    )
                out["safety_rails"] = merged_sr
            else:
                merged_sr = copy.deepcopy(v)
                if "forbidden_path_patterns" in merged_sr:
                    merged_sr["forbidden_path_patterns"] = _union_pattern_list(
                        None,
                        merged_sr.get("forbidden_path_patterns"),
                    )
                out["safety_rails"] = merged_sr
        elif k == "gear_state" and isinstance(v, dict) and isinstance(out.get(k), dict):
            merged_gs = _deep_merge(out[k], v)
            ov_has_active = isinstance(v.get("active_gear"), str) and bool(v["active_gear"].strip())
            ov_has_default = isinstance(v.get("default"), str) and bool(v["default"].strip())
            if ov_has_active:
                merged_gs["default"] = merged_gs["active_gear"]
            elif ov_has_default:
                merged_gs["active_gear"] = merged_gs["default"]
            out["gear_state"] = merged_gs
        elif k == "shift_budgets" and isinstance(v, dict) and isinstance(out.get(k), dict):
            merged_sb = _deep_merge(out[k], v)
            explicit_top = {
                bk
                for bk, bv in v.items()
                if bk != "by_level" and isinstance(bv, (int, float)) and not isinstance(bv, bool)
            }
            if explicit_top and isinstance(merged_sb.get("by_level"), dict):
                v_by_level_raw = v.get("by_level") if isinstance(v.get("by_level"), dict) else {}
                v_by_level_keys: dict[str, set[str]] = {}
                for raw_lvl, raw_tier in v_by_level_raw.items():
                    norm_lvl = normalize_shift_budget_level(raw_lvl)
                    if norm_lvl is not None and isinstance(raw_tier, dict):
                        v_by_level_keys.setdefault(norm_lvl, set()).update(raw_tier.keys())
                for lvl_key, tier_dict in merged_sb["by_level"].items():
                    if not isinstance(tier_dict, dict):
                        continue
                    norm_lvl = normalize_shift_budget_level(lvl_key)
                    explicit_lvl_keys = v_by_level_keys.get(norm_lvl, set()) if norm_lvl is not None else set()
                    for bk in explicit_top:
                        if bk in tier_dict and bk not in explicit_lvl_keys:
                            del tier_dict[bk]
            out["shift_budgets"] = merged_sb
        elif k == "live_hooks" and isinstance(v, dict):
            norm_v = _normalize_live_hooks_dict(v)
            if isinstance(out.get(k), dict):
                merged_hooks = _normalize_live_hooks_dict(out[k])
                merged_hooks.update(norm_v)
                out[k] = merged_hooks
            else:
                out[k] = norm_v
        elif isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _normalize_legacy_keys(raw: dict[str, Any]) -> dict[str, Any]:
    """Map flat legacy ORG_CONFIG.json keys into nested Fractalpus schema."""
    data = copy.deepcopy(raw)
    models = dict(data.get("models") or {}) if isinstance(data.get("models"), dict) else {}
    legacy_model_map = {
        "default_l0_model": "l0",
        "default_l1_model": "l1",
        "default_l2_model": "l2",
        "default_worker_model": "worker",
        "default_subagent_model": "subagent",
        "default_peer_sniper_model": "peer_sniper",
    }
    for old_k, new_k in legacy_model_map.items():
        val = data.get(old_k)
        if isinstance(val, str) and val.strip():
            models.setdefault(new_k, val.strip())
            if old_k == "default_subagent_model" and "default_worker_model" not in data:
                models.setdefault("worker", val.strip())
    if models:
        data["models"] = models

    if isinstance(data.get("shift_thresholds"), dict):
        sb = dict(data.get("shift_budgets") or {}) if isinstance(data.get("shift_budgets"), dict) else {}
        for k, v in data["shift_thresholds"].items():
            if k == "yellow_compactions":
                sb.setdefault("pcp_rotation_compactions", v)
            else:
                sb.setdefault(k, v)
        data["shift_budgets"] = sb

    paths = dict(data.get("paths") or {}) if isinstance(data.get("paths"), dict) else {}
    for pk in ("worktree_root", "ops_runtime_dir", "current_state_path", "shifts_dir"):
        val = data.get(pk)
        if isinstance(val, str) and val.strip():
            paths.setdefault(pk, val.strip())
    if paths:
        data["paths"] = paths

    idef = dict(data.get("interactive_defaults") or {}) if isinstance(data.get("interactive_defaults"), dict) else {}
    if isinstance(data.get("default_interactive_level"), str) and data["default_interactive_level"].strip():
        idef.setdefault("level", data["default_interactive_level"].strip())
    if isinstance(data.get("default_interactive_role"), str) and data["default_interactive_role"].strip():
        idef.setdefault("role", data["default_interactive_role"].strip())
    if idef:
        data["interactive_defaults"] = idef

    gh = copy.deepcopy(data.get("github")) if isinstance(data.get("github"), dict) else {}
    legacy_gh_board = data.get("github_board")
    if isinstance(legacy_gh_board, dict):
        if isinstance(legacy_gh_board.get("repo"), str) and legacy_gh_board["repo"].strip():
            gh.setdefault("repo", legacy_gh_board["repo"].strip())
        if isinstance(legacy_gh_board.get("area_labels"), list):
            gh.setdefault("area_labels", copy.deepcopy(legacy_gh_board["area_labels"]))
        if "require_issue_binding" in legacy_gh_board:
            gh.setdefault("enforce_issue_binding", legacy_gh_board["require_issue_binding"])
    if isinstance(data.get("github_repo"), str) and data["github_repo"].strip():
        gh.setdefault("repo", data["github_repo"].strip())
    if isinstance(data.get("github_area_labels"), list):
        gh.setdefault("area_labels", copy.deepcopy(data["github_area_labels"]))
    if isinstance(data.get("peer_swarms"), list):
        gh.setdefault("peer_swarms", copy.deepcopy(data["peer_swarms"]))
    if gh:
        data["github"] = gh

    raw_sr = data.get("safety_rails")
    sr = dict(raw_sr) if isinstance(raw_sr, dict) else {}
    if isinstance(data.get("forbidden_path_patterns"), list):
        sr.setdefault("forbidden_path_patterns", data["forbidden_path_patterns"])
    if sr:
        data["safety_rails"] = sr
    elif "safety_rails" in data and not isinstance(raw_sr, dict):
        data.pop("safety_rails", None)

    if "banned_models" in data:
        if data["banned_models"] is None:
            data.pop("banned_models", None)
        else:
            data["banned_models"] = _normalize_banned_models(data["banned_models"])

    return data


def find_repo_root(cwd: str | Path | None = None) -> Path | None:
    start = Path(cwd) if cwd else Path.cwd()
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


def resolve_primary_repo_root(repo_root: str | Path) -> Path | None:
    """Resolve the primary repository root for a linked git worktree.

    Pure-Python (zero subprocess calls): normalizes ``repo_root`` via
    ``find_repo_root`` (walking upward to ``.git`` if ``find_repo_root`` stops
    at a nested directory containing only ``.ops``), then inspects
    ``<root>/.git`` when it is a regular file pointing to a worktree gitdir
    containing a ``commondir`` file. Returns ``None`` for normal repos, bare
    repos, submodules (no ``commondir`` file), self-loops, non-git directories,
    or any malformed/unreadable metadata.
    """
    try:
        start_path = Path(repo_root).resolve()
        if start_path.is_file():
            start_path = start_path.parent
        root_path = find_repo_root(start_path)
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
        gitdir_arg = (
            Path(raw_gitdir)
            if os.name == "nt"
            else Path(raw_gitdir.replace("\\", "/"))
        )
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
            Path(commondir_text)
            if os.name == "nt"
            else Path(commondir_text.replace("\\", "/"))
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


def resolve_ops_root(cwd: str | Path | None = None, *, filename: str | None = None) -> Path:
    """Resolve the canonical ``.ops`` directory for a repo or linked git worktree.

    Pure-Python (zero subprocess calls):
      - When ``filename`` is given, prefer worktree-local override
        ``<repo_root>/.ops/<filename>``, then primary repo
        ``<primary_root>/.ops/<filename>``, then ``<primary_root>/.ops`` if it
        exists, else ``<repo_root>/.ops``.
      - When ``filename`` is ``None`` (shared append-only state such as
        ``graveyard.jsonl``), prefer ``<primary_root>/.ops`` if it exists, then
        ``<repo_root>/.ops`` if it exists, else ``<primary_root or repo_root>/.ops``.

    Respects ``FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT``.
    """
    start = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    repo_root = find_repo_root(start) or start
    should_inherit = not _is_truthy_env("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT")
    primary_root = resolve_primary_repo_root(repo_root) if should_inherit else None
    repo_ops = repo_root / ".ops"
    primary_ops = primary_root / ".ops" if primary_root is not None else None
    if filename is not None and str(filename):
        if (repo_ops / filename).exists():
            return repo_ops
        if primary_ops is not None and (primary_ops / filename).exists():
            return primary_ops
        if primary_ops is not None and primary_ops.is_dir():
            return primary_ops
        return repo_ops
    if primary_ops is not None and primary_ops.is_dir():
        return primary_ops
    if repo_ops.is_dir():
        return repo_ops
    return primary_ops if primary_ops is not None else repo_ops


def resolve_local_config_path(repo_root: str | Path) -> Path:
    """Return the path to a repo's machine-local override file (`.ops/fractalpus.local.json`)."""
    return Path(repo_root) / ".ops" / LOCAL_CONFIG_FILENAME


def has_local_config(repo_root: str | Path) -> bool:
    """Return True if `<repo_root>/.ops/fractalpus.local.json` exists as a regular file."""
    return resolve_local_config_path(repo_root).is_file()


def load_local_team_config(repo_root: str | Path) -> dict[str, Any]:
    """Read team identity from `<repo_root>/.ops/fractalpus.local.json`.

    Returns normalized ``{"handle": str, "branch_prefix": str, "joined_utc": str}``
    or ``{}`` if missing or unset.
    """
    data = _read_json_dict(resolve_local_config_path(repo_root))
    raw_team = data.get("team")
    if not isinstance(raw_team, dict):
        return {}
    handle = raw_team.get("handle")
    branch_prefix = raw_team.get("branch_prefix")
    joined_utc = raw_team.get("joined_utc")
    norm = {
        "handle": handle.strip() if isinstance(handle, str) else "",
        "branch_prefix": branch_prefix.strip() if isinstance(branch_prefix, str) else "",
        "joined_utc": joined_utc.strip() if isinstance(joined_utc, str) else "",
    }
    if not any(norm.values()):
        return {}
    return norm


def windows_silent_subprocess_kwargs() -> dict[str, Any]:
    """Return pure-stdlib subprocess kwargs that prevent console popups on Windows."""
    if sys.platform != "win32":
        return {}
    kwargs: dict[str, Any] = {
        "creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)),
    }
    if hasattr(subprocess, "STARTUPINFO"):
        si = subprocess.STARTUPINFO()
        si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
        si.wShowWindow = int(getattr(subprocess, "SW_HIDE", 0))
        kwargs["startupinfo"] = si
    return kwargs


def is_local_config_gitignored(repo_root: str | Path) -> tuple[bool, str]:
    """Verify `.ops/fractalpus.local.json` is untracked and gitignored (fail-closed)."""
    rel = f".ops/{LOCAL_CONFIG_FILENAME}"
    root = str(repo_root)
    try:
        inside = subprocess.run(
            ["git", "-C", root, "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
            return False, "not a git repository"

        tracked = subprocess.run(
            ["git", "-C", root, "ls-files", "--error-unmatch", rel],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if tracked.returncode == 0:
            return False, f"{rel} is tracked by git"

        ignored = subprocess.run(
            ["git", "-C", root, "check-ignore", "-q", rel],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if ignored.returncode != 0:
            return False, f"{rel} is not gitignored"
    except FileNotFoundError:
        return False, "git executable not found"
    except subprocess.TimeoutExpired:
        return False, "git command timed out"
    except OSError as exc:
        return False, f"git check failed: {exc}"
    return True, "ok"


def _default_user_config_paths() -> list[Path]:
    """Return ordered user config paths (lowest -> highest precedence)."""
    env_p = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if env_p:
        return [Path(env_p)]
    home = Path.home()
    return [
        home / ".config" / "fractalpus" / "config.json",
        home / ".fractalpus" / "config.json",
    ]


def _default_user_config_path() -> Path:
    return _default_user_config_paths()[0]


def _is_truthy_env(env_key: str) -> bool:
    """Return True when env var is set to a truthy boolean string."""
    return os.environ.get(env_key, "").strip().lower() in ("1", "true", "yes", "on")


_LOCKED_MODEL_TIER_KEYS: tuple[str, ...] = (
    "l0",
    "l1",
    "l2",
    "l3",
    "l3_subagent",
    "worker",
    "subagent",
    "peer_sniper",
    "peer_sniper_effort",
)
_LOCKED_MODEL_ALLOWLIST_KEYS: tuple[str, ...] = (
    "allowed_l0_models",
    "allowed_child_models",
)
_LOCKED_MODEL_EXTRA_KEYS: tuple[str, ...] = (
    "aliases",
)


def _strip_locked_model_overrides(rcfg_norm: dict[str, Any]) -> dict[str, Any]:
    """Strip model tier, allowlist, and alias overrides from a repo config when model_lock is active."""
    filtered = copy.deepcopy(rcfg_norm)
    filtered.pop("model_lock", None)
    if "models" not in filtered:
        return filtered
    f_models = filtered["models"]
    if not isinstance(f_models, dict):
        # Discard non-dict repo `models` (e.g. null) so it cannot wipe locked models dict.
        filtered.pop("models", None)
        return filtered
    for key in _LOCKED_MODEL_TIER_KEYS:
        f_models.pop(key, None)
    for key in _LOCKED_MODEL_ALLOWLIST_KEYS:
        f_models.pop(key, None)
    for key in _LOCKED_MODEL_EXTRA_KEYS:
        f_models.pop(key, None)
    if not f_models:
        filtered.pop("models", None)
    return filtered


def _is_model_lock_active(cfg: dict[str, Any]) -> bool:
    """Return True when user config sets model_lock=true or FRACTALPUS_MODEL_LOCK is truthy."""
    return bool(cfg.get("model_lock")) or _is_truthy_env("FRACTALPUS_MODEL_LOCK")


def _apply_env_overrides(cfg: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(cfg)
    models = out.setdefault("models", {})
    for tier, env_key in (
        ("l0", "FRACTALPUS_MODEL_L0"),
        ("l1", "FRACTALPUS_MODEL_L1"),
        ("l2", "FRACTALPUS_MODEL_L2"),
        ("l3", "FRACTALPUS_MODEL_L3"),
        ("l3_subagent", "FRACTALPUS_MODEL_L3_SUBAGENT"),
        ("worker", "FRACTALPUS_MODEL_WORKER"),
        ("subagent", "FRACTALPUS_MODEL_SUBAGENT"),
        ("peer_sniper", "FRACTALPUS_MODEL_PEER_SNIPER"),
        ("peer_sniper_effort", "FRACTALPUS_PEER_SNIPER_EFFORT"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            models[tier] = val

    banned_env = os.environ.get("FRACTALPUS_BANNED_MODELS", "").strip()
    banned_mode_env = os.environ.get("FRACTALPUS_BANNED_MODELS_MODE", "").strip().lower()
    unban_env = os.environ.get("FRACTALPUS_UNBAN_MODELS", "").strip()
    if banned_env or banned_mode_env or unban_env:
        bm_layer: dict[str, Any] = {}
        if banned_mode_env:
            if banned_mode_env not in ("merge", "replace"):
                raise ConfigError(
                    f"FRACTALPUS_BANNED_MODELS_MODE must be 'merge' or 'replace', got {banned_mode_env!r}."
                )
            bm_layer["mode"] = banned_mode_env
        if banned_env:
            bm_layer["universal_substrings"] = [
                s.strip().lower() for s in banned_env.split(",") if s.strip()
            ]
        if unban_env:
            bm_layer["unban_substrings"] = [
                s.strip().lower() for s in unban_env.split(",") if s.strip()
            ]
        out["banned_models"] = _apply_banned_models_layer(out.get("banned_models"), bm_layer)

    paths = out.setdefault("paths", {})
    for pk, env_key in (
        ("worktree_root", "FRACTALPUS_WORKTREE_ROOT"),
        ("ops_runtime_dir", "FRACTALPUS_OPS_RUNTIME_DIR"),
        ("current_state_path", "FRACTALPUS_CURRENT_STATE_PATH"),
        ("shifts_dir", "FRACTALPUS_SHIFTS_DIR"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            paths[pk] = val

    gh_repo = os.environ.get("FRACTALPUS_GITHUB_REPO", "").strip()
    if gh_repo:
        out.setdefault("github", {})["repo"] = gh_repo

    proj_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    if proj_id:
        out["antigravity_project_id"] = proj_id

    return out


def _enforce_overlay_invariants(
    base: dict[str, Any],
    merged: dict[str, Any],
    *,
    is_preset_or_explicit: bool,
) -> dict[str, Any]:
    """Protect canonical dict sections and universal bans on preset/explicit overlays."""
    if not is_preset_or_explicit:
        return merged
    out = copy.deepcopy(merged)
    for k, v in base.items():
        if isinstance(v, dict) and (k not in out or not isinstance(out.get(k), dict)):
            out[k] = copy.deepcopy(v)
    base_bm = _normalize_banned_models(base.get("banned_models"))
    merged_bm = _normalize_banned_models(out.get("banned_models"))
    floor_univ = _union_str_list(
        CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS,
        base_bm.get("universal_substrings"),
        "banned_models.universal_substrings",
    )
    merged_bm["universal_substrings"] = _union_str_list(
        floor_univ,
        merged_bm.get("universal_substrings"),
        "banned_models.universal_substrings",
    )
    out["banned_models"] = merged_bm
    return out


def load_config(
    cwd: str | Path | None = None,
    *,
    plugin_root: Path | None = None,
    user_config_path: str | Path | None = None,
    explicit_config_path: str | Path | None = None,
    inherit_worktree_config: bool = True,
) -> dict[str, Any]:
    """Load merged Fractalpus config dict."""
    proot = resolve_plugin_root(plugin_root)
    plugin_defaults = _read_json_dict(proot / "fractalpus.config.json")
    cfg = _deep_merge(_FALLBACK_DEFAULTS, _normalize_legacy_keys(plugin_defaults))

    # 2. User-level configs (XDG ~/.config/fractalpus/config.json -> ~/.fractalpus/config.json)
    #    or explicit user_config_path / $FRACTALPUS_USER_CONFIG (overrides both).
    ucfg_paths = [Path(user_config_path)] if user_config_path else _default_user_config_paths()
    for ucfg_path in ucfg_paths:
        ucfg = _read_json_dict(ucfg_path)
        if ucfg:
            cfg = _deep_merge(cfg, _normalize_legacy_keys(ucfg))

    # 3. Committed repo-level config (.ops/ORG_CONFIG.json then .ops/fractalpus.json)
    # 4. Machine-local gitignored repo override (.ops/fractalpus.local.json)
    #    For linked git worktrees, inherit primary repo's .ops/ configs first so
    #    worktree-local files override them while missing files are inherited.
    model_lock_active = _is_model_lock_active(cfg)
    repo_root = find_repo_root(cwd) if cwd is not None else find_repo_root()
    if repo_root is not None:
        should_inherit = inherit_worktree_config and not _is_truthy_env(
            "FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT"
        )
        primary_root = resolve_primary_repo_root(repo_root) if should_inherit else None
        repo_roots: list[Path] = []
        if primary_root is not None:
            repo_roots.append(primary_root)
        repo_roots.append(repo_root)
        for cur_root in repo_roots:
            ops_dir = cur_root / ".ops"
            for fname in REPO_CONFIG_FILENAMES:
                rcfg = _read_json_dict(ops_dir / fname)
                if rcfg:
                    rcfg_norm = _normalize_legacy_keys(rcfg)
                    rcfg_norm.pop("model_lock", None)
                    if model_lock_active:
                        rcfg_norm = _strip_locked_model_overrides(rcfg_norm)
                    base_cfg = cfg
                    cfg = _deep_merge(base_cfg, rcfg_norm)
                    if "preset_name" in rcfg_norm:
                        cfg = _enforce_overlay_invariants(
                            base_cfg,
                            cfg,
                            is_preset_or_explicit=True,
                        )

    # 5. Explicit override JSON ($FRACTALPUS_CONFIG or arg)
    exp = Path(explicit_config_path) if explicit_config_path else (
        Path(os.environ["FRACTALPUS_CONFIG"]) if os.environ.get("FRACTALPUS_CONFIG", "").strip() else None
    )
    if exp is not None:
        ecfg = _read_json_dict(exp)
        if ecfg:
            base_cfg = cfg
            cfg = _deep_merge(base_cfg, _normalize_legacy_keys(ecfg))
            cfg = _enforce_overlay_invariants(
                base_cfg,
                cfg,
                is_preset_or_explicit=True,
            )

    # 6. Env var overrides
    return _apply_env_overrides(cfg)


def load_preset(
    preset_path: str | Path,
    *,
    cwd: str | Path | None = None,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    """Load and merge a preset overlay JSON file onto the effective config."""
    p = Path(preset_path)
    if not p.is_file():
        raise ConfigError(f"Preset file not found: '{p}'")
    return load_config(
        cwd=cwd,
        plugin_root=plugin_root,
        explicit_config_path=p,
    )


def resolve_model_alias(model: str, cfg: dict[str, Any]) -> str:
    """Resolve model alias case-insensitively across multiple hops with cycle guard."""
    raw = str(model or "").strip()
    if not raw:
        return model
    ci_map: dict[str, str] = dict(_BUILTIN_MODEL_ALIASES)
    models_cfg = cfg.get("models") if isinstance(cfg, dict) else None
    aliases = models_cfg.get("aliases") if isinstance(models_cfg, dict) else None
    if isinstance(aliases, dict):
        for k, v in aliases.items():
            if isinstance(k, str) and isinstance(v, str):
                ks = k.strip().lower()
                vs = v.strip()
                if ks and vs:
                    ci_map[ks] = vs
    cur = raw
    visited: set[str] = set()
    while True:
        low = cur.lower()
        if low in visited:
            # Cycle detected; return original input safely.
            return raw
        visited.add(low)
        nxt = ci_map.get(low)
        if not nxt:
            return cur
        cur = nxt


def _normalize_tier_key(tier: str) -> str:
    key = str(tier or "").strip().lower()
    if key in ("0", "level0", "level-0"):
        return "l0"
    if key in ("1", "level1", "level-1"):
        return "l1"
    if key in ("2", "level2", "level-2"):
        return "l2"
    if key in ("3", "level3", "level-3", "level_3"):
        return "l3"
    if key in ("l3_subagent", "l3-subagent"):
        return "l3_subagent"
    if key in ("swarm", "swarm_worker", "specialist"):
        return "worker"
    return key


def resolve_role_model_override(
    role: str,
    *,
    allow_l0: bool = False,
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> str | None:
    """Resolve optional `models.role_overrides[<role>]` honoring tier aliases and bans."""
    raw_role = str(role or "").strip().lower()
    if not raw_role:
        return None
    loaded = cfg if cfg is not None else load_config(cwd)
    models = loaded.get("models") or {}
    overrides = models.get("role_overrides")
    if not isinstance(overrides, dict):
        return None

    norm_role = raw_role.replace("-", "_").replace(" ", "_")
    target = ""
    for candidate_key in (raw_role, norm_role):
        val = overrides.get(candidate_key)
        if isinstance(val, str) and val.strip():
            target = val.strip()
            break
    if not target:
        for k, v in overrides.items():
            if isinstance(k, str) and k.strip().lower().replace("-", "_").replace(" ", "_") == norm_role:
                if isinstance(v, str) and v.strip():
                    target = v.strip()
                    break
    if not target:
        return None

    tier_key = _normalize_tier_key(target)
    if tier_key in ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper"):
        tier_val = str(models.get(tier_key) or "").strip()
        resolved = resolve_model_alias(tier_val, loaded) if tier_val else ""
    else:
        resolved = resolve_model_alias(target, loaded)

    if not resolved:
        return None
    banned, _ = is_model_banned(resolved, allow_l0=allow_l0, cfg=loaded)
    if banned:
        return None
    return resolved


def resolve_model(
    tier: str,
    *,
    explicit: str = "",
    role: str | None = None,
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> str:
    loaded = cfg if cfg is not None else load_config(cwd)
    key = _normalize_tier_key(tier)
    allow_l0 = key == "l0"
    if explicit.strip():
        resolved = resolve_model_alias(explicit.strip(), loaded)
        banned, sub = is_model_banned(resolved, allow_l0=allow_l0, cfg=loaded)
        if banned:
            raise ValueError(
                f"Model '{resolved}' (explicit='{explicit.strip()}') is banned by policy substring '{sub}'."
            )
        return resolved
    routing = loaded.get("routing") if isinstance(loaded.get("routing"), dict) else {}
    respect_overrides = _coerce_bool(routing.get("respect_role_overrides", True), True)
    if role and respect_overrides:
        override = resolve_role_model_override(role, allow_l0=allow_l0, cfg=loaded)
        if override:
            return override
    models = loaded.get("models") or {}
    if key == "peer_sniper":
        raw_ps = (
            models.get("peer_sniper")
            if "peer_sniper" in models
            else _FALLBACK_DEFAULTS["models"].get("peer_sniper")
        )
        val = str(raw_ps).strip() if raw_ps is not None else ""
        if not val:
            raise ValueError(
                "No available model for tier 'peer_sniper' (explicitly disabled or empty; refusing L2 fallback)."
            )
    else:
        val = str(models.get(key) or models.get("l2") or "").strip()
        if not val:
            fb_models = _FALLBACK_DEFAULTS["models"]
            val = str(fb_models.get(key) or fb_models.get("l2") or "").strip()
    resolved = resolve_model_alias(val, loaded)
    banned, sub = is_model_banned(resolved, allow_l0=allow_l0, cfg=loaded)
    if banned:
        raise ValueError(
            f"Model '{resolved}' for tier '{key}' is banned by policy substring '{sub}'."
        )
    return resolved


def resolve_banned_substrings(
    *,
    allow_l0: bool = False,
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[str, ...]:
    loaded = cfg if cfg is not None else load_config(cwd)
    bm = _normalize_banned_models(loaded.get("banned_models"))
    univ = bm["universal_substrings"]
    if allow_l0:
        return tuple(dict.fromkeys(univ))
    child_only = bm["child_only_substrings"]
    return tuple(dict.fromkeys(univ + child_only))


def is_model_banned(
    model: str,
    *,
    allow_l0: bool = False,
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    raw = str(model or "").strip()
    if not raw:
        return False, None
    loaded = cfg if cfg is not None else load_config(cwd)
    canonical = resolve_model_alias(raw, loaded)
    bm = _normalize_banned_models(loaded.get("banned_models"))
    raw_allow = bm["allow_overrides"]
    if isinstance(raw_allow, list):
        allow_set = set(raw_allow)
    elif isinstance(raw_allow, dict):
        wildcard = raw_allow.get("*")
        allow_set = set(wildcard) if isinstance(wildcard, list) else set()
    else:
        allow_set = set()
    raw_low = raw.lower()
    canon_low = canonical.lower()
    if raw_low in allow_set or canon_low in allow_set:
        return False, None
    candidates = [raw_low]
    if canon_low != raw_low:
        candidates.append(canon_low)
    subs = resolve_banned_substrings(allow_l0=allow_l0, cfg=loaded)
    for cand in candidates:
        for sub in subs:
            if sub in cand:
                return True, sub
    if not allow_l0:
        unban_all = set(bm["unban_substrings"]) | set(bm["child_only_unban_substrings"])
        if "orchestrator" not in unban_all and any("orchestrator" in cand for cand in candidates):
            return True, "orchestrator"
    return False, None


def resolve_allowed_models(
    *,
    allow_l0: bool = False,
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> frozenset[str]:
    loaded = cfg if cfg is not None else load_config(cwd)
    models = loaded.get("models") or {}
    if allow_l0:
        base = [
            resolve_model_alias(str(m).strip(), loaded)
            for m in (models.get("allowed_l0_models") or [])
            if str(m).strip()
        ]
        configured = str(models.get("l0") or "").strip()
        if configured:
            base.append(resolve_model_alias(configured, loaded))
        return frozenset(m for m in base if not is_model_banned(m, allow_l0=True, cfg=loaded)[0])

    raw_child_candidates: list[str] = [
        str(m).strip()
        for m in (models.get("allowed_child_models") or [])
        if str(m).strip()
    ]
    for tier in ("l1", "l2", "l3", "l3_subagent", "worker", "subagent"):
        configured = str(models.get(tier) or "").strip()
        if configured:
            raw_child_candidates.append(configured)
    return frozenset(
        resolve_model_alias(m, loaded)
        for m in raw_child_candidates
        if not is_model_banned(m, allow_l0=False, cfg=loaded)[0]
    )


def resolve_allowed_peer_sniper_models(
    *,
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> frozenset[str]:
    loaded = cfg if cfg is not None else load_config(cwd)
    models = loaded.get("models") or {}
    base = [
        resolve_model_alias(str(m).strip(), loaded)
        for m in (models.get("allowed_peer_sniper_models") or [])
        if str(m).strip()
    ]
    configured = str(models.get("peer_sniper") or "").strip()
    if configured:
        base.append(resolve_model_alias(configured, loaded))
    return frozenset(m for m in base if not is_model_banned(m, allow_l0=True, cfg=loaded)[0])


def is_airgap_mode(cfg: dict[str, Any] | None = None) -> bool:
    """Return True when privacy.airgap_mode is enabled in the effective config."""
    loaded = cfg if cfg is not None else load_config()
    privacy = loaded.get("privacy") if isinstance(loaded.get("privacy"), dict) else {}
    return _coerce_bool(privacy.get("airgap_mode"), False)


def is_tablet_export_enabled(cfg: dict[str, Any] | None = None) -> bool:
    """Return True when federated_tablets.export_enabled is enabled in the effective config."""
    loaded = cfg if cfg is not None else load_config()
    ft = loaded.get("federated_tablets") if isinstance(loaded.get("federated_tablets"), dict) else {}
    return _coerce_bool(ft.get("export_enabled"), False)


def resolve_paths(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, str]:
    """Return normalized `paths` dict from the effective merged config."""
    loaded = cfg if cfg is not None else load_config(cwd)
    base = dict(_FALLBACK_DEFAULTS["paths"])
    ov = loaded.get("paths")
    if isinstance(ov, dict):
        for k in base:
            if k in ov and ov[k] is not None:
                base[k] = str(ov[k]).strip()
    if is_airgap_mode(loaded):
        root = Path(repo_root) if repo_root is not None else (Path(cwd) if cwd is not None else Path.cwd())
        ops_dir = root / ".ops"
        base["ops_runtime_dir"] = str(ops_dir)
        base["shifts_dir"] = str(ops_dir / "shifts")
        base["element_store_db"] = str(ops_dir / "element_store.db")
        base["budget_ledger_db"] = str(ops_dir / "budget_ledger.db")
        base["smartscripts_dir"] = str(ops_dir / "smartscripts")
    return base


_VALID_SHIFT_BUDGET_LEVELS: dict[str, str] = {
    "l0": "L0",
    "l1": "L1",
    "l2": "L2",
    "l3": "L3",
    "worker": "worker",
}


def normalize_shift_budget_level(level: Any) -> str | None:
    """Normalize a tier key to canonical ``L0``, ``L1``, ``L2``, ``L3``, or ``worker``."""
    if not isinstance(level, str):
        return None
    return _VALID_SHIFT_BUDGET_LEVELS.get(level.strip().lower())


def validate_shift_budgets_by_level(raw_budgets: Any) -> list[str]:
    """Validate optional ``shift_budgets.by_level`` overrides and return error strings."""
    if not isinstance(raw_budgets, dict):
        return []
    by_level = raw_budgets.get("by_level")
    if by_level is None:
        return []
    if not isinstance(by_level, dict):
        return ["shift_budgets.by_level must be an object"]
    allowed_keys = set(_FALLBACK_DEFAULTS["shift_budgets"].keys())
    errors: list[str] = []
    for raw_lvl, tier_ov in by_level.items():
        norm_lvl = normalize_shift_budget_level(raw_lvl)
        if norm_lvl is None:
            errors.append(
                f"shift_budgets.by_level has unknown level key {raw_lvl!r} "
                "(expected L0, L1, L2, L3, or worker)"
            )
            continue
        if not isinstance(tier_ov, dict):
            errors.append(f"shift_budgets.by_level.{raw_lvl} must be an object")
            continue
        for k, v in tier_ov.items():
            if k not in allowed_keys:
                errors.append(f"shift_budgets.by_level.{raw_lvl}.{k} is not a recognized shift_budgets key")
            elif not isinstance(v, (int, float)) or isinstance(v, bool):
                errors.append(f"shift_budgets.by_level.{raw_lvl}.{k} must be a number")
    return errors


def resolve_context_window_tokens(
    model_name: str | None = None,
    *,
    cfg: dict[str, Any] | None = None,
    cwd: str | Path | None = None,
) -> int:
    """Resolve context window size dynamically for *model_name* (default 1M)."""
    loaded = cfg if cfg is not None else load_config(cwd)
    sb = loaded.get("shift_budgets") if isinstance(loaded, dict) else None
    configured = sb.get("context_window_tokens") if isinstance(sb, dict) else None
    if isinstance(configured, (int, float)) and not isinstance(configured, bool) and configured > 0:
        default_window = int(configured)
    else:
        default_window = int(_FALLBACK_DEFAULTS["shift_budgets"]["context_window_tokens"])
    if not model_name:
        return default_window
    low = str(model_name).strip().lower()
    if "gemini" in low or "neon" in low or "helium" in low or "carbon" in low:
        return max(default_window, 1_000_000)
    if "deepseek" in low:
        return max(default_window, 1_048_576)
    return default_window


def resolve_shift_budgets(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
    level: str | None = None,
) -> dict[str, float]:
    loaded = cfg if cfg is not None else load_config(cwd)
    base = {k: float(v) for k, v in _FALLBACK_DEFAULTS["shift_budgets"].items() if not isinstance(v, bool)}
    base["context_first_when_tokens_present"] = (
        1.0 if bool(_FALLBACK_DEFAULTS["shift_budgets"].get("context_first_when_tokens_present", False)) else 0.0
    )
    ov = loaded.get("shift_budgets")
    if isinstance(ov, dict):
        for k in base:
            if k in ov:
                if isinstance(ov[k], bool):
                    base[k] = 1.0 if ov[k] else 0.0
                elif isinstance(ov[k], (int, float)):
                    base[k] = float(ov[k])
    norm_level = normalize_shift_budget_level(level)
    if norm_level is not None:
        by_level = ov.get("by_level") if isinstance(ov, dict) else None
        if isinstance(by_level, dict):
            for raw_lvl, tier_ov in by_level.items():
                if normalize_shift_budget_level(raw_lvl) == norm_level and isinstance(tier_ov, dict):
                    for k in base:
                        if k in tier_ov:
                            if isinstance(tier_ov[k], bool):
                                base[k] = 1.0 if tier_ov[k] else 0.0
                            elif isinstance(tier_ov[k], (int, float)):
                                base[k] = float(tier_ov[k])
                    break
    return base


def resolve_forbidden_patterns(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> list[re.Pattern[str]]:
    loaded: Any = cfg if cfg is not None else load_config(cwd)
    sr = loaded.get("safety_rails") if isinstance(loaded, dict) else None
    raw_pats = sr.get("forbidden_path_patterns") if isinstance(sr, dict) else None
    fallback_floor = _FALLBACK_DEFAULTS["safety_rails"]["forbidden_path_patterns"]
    pats = _union_pattern_list(
        fallback_floor,
        raw_pats if isinstance(raw_pats, (list, tuple)) else None,
    )
    out: list[re.Pattern[str]] = []
    for p in pats:
        if isinstance(p, str) and p.strip():
            try:
                out.append(re.compile(p, re.IGNORECASE))
            except re.error:
                continue
    return out


def _coerce_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    if isinstance(val, int):
        return bool(val)
    return default


def resolve_github(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized first-class `github` config dict (merging legacy aliases cleanly)."""
    loaded = cfg if cfg is not None else load_config(cwd)
    base = copy.deepcopy(_FALLBACK_DEFAULTS["github"])
    ov = loaded.get("github") if isinstance(loaded.get("github"), dict) else {}
    legacy_board = loaded.get("github_board") if isinstance(loaded.get("github_board"), dict) else {}

    repo_val = ov.get("repo") if "repo" in ov else legacy_board.get("repo", base["repo"])
    base["repo"] = str(repo_val or "").strip()

    if "enforce_issue_binding" in ov:
        base["enforce_issue_binding"] = _coerce_bool(ov["enforce_issue_binding"], True)
    elif "require_issue_binding" in legacy_board:
        base["enforce_issue_binding"] = _coerce_bool(legacy_board["require_issue_binding"], True)

    if "require_sub_issues_per_wave" in ov:
        base["require_sub_issues_per_wave"] = _coerce_bool(ov["require_sub_issues_per_wave"], True)

    raw_labels = ov.get("labels")
    if isinstance(raw_labels, dict):
        labels = copy.deepcopy(base["labels"])
        for grp, items in raw_labels.items():
            if isinstance(items, list):
                labels[str(grp).strip()] = [str(x).strip() for x in items if str(x).strip()]
        base["labels"] = labels

    area_src = ov.get("area_labels") if isinstance(ov.get("area_labels"), list) else legacy_board.get("area_labels")
    if isinstance(area_src, list):
        base["area_labels"] = [copy.deepcopy(a) for a in area_src if isinstance(a, dict) and str(a.get("name") or "").strip()]
    else:
        base["area_labels"] = []

    peers_src = ov.get("peer_swarms") if "peer_swarms" in ov else loaded.get("peer_swarms")
    if isinstance(peers_src, list):
        base["peer_swarms"] = [
            copy.deepcopy(p) for p in peers_src if isinstance(p, dict) and str(p.get("owner_label") or "").strip()
        ]
    else:
        base["peer_swarms"] = []
    return base


def resolve_github_repo(
    explicit: str = "",
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> str:
    if explicit.strip():
        return explicit.strip()
    return resolve_github(cwd=cwd, cfg=cfg)["repo"]


def resolve_peer_swarms(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    return resolve_github(cwd=cwd, cfg=cfg)["peer_swarms"]


def resolve_topology(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized topology config.

    Legacy integer file-count cap keys are silently ignored so older user
    configs load cleanly without re-imposing numeric file-count cutoffs;
    semantic coupling routing governs sniper vs. 4-tier escalation.
    """
    loaded = cfg if cfg is not None else load_config(cwd)
    base = copy.deepcopy(_FALLBACK_DEFAULTS["topology"])
    ov = loaded.get("topology")
    if isinstance(ov, dict):
        fanout_ov = ov.get("fanout_law")
        if isinstance(fanout_ov, dict):
            fanout = dict(base["fanout_law"])
            for k, v in fanout_ov.items():
                key = str(k).strip().upper()
                if key in ("L0", "L1", "L2", "L3") and isinstance(v, str) and v.strip():
                    fanout[key] = v.strip()
            base["fanout_law"] = fanout
        if "enforce_topology_hook" in ov:
            val = ov["enforce_topology_hook"]
            if isinstance(val, bool):
                base["enforce_topology_hook"] = val
            elif isinstance(val, str):
                low = val.strip().lower()
                if low in ("true", "1", "yes", "on"):
                    base["enforce_topology_hook"] = True
                elif low in ("false", "0", "no", "off"):
                    base["enforce_topology_hook"] = False
            elif isinstance(val, int):
                base["enforce_topology_hook"] = bool(val)
        forbid_ov = ov.get("forbid_direct_code_edits_at")
        if isinstance(forbid_ov, list):
            base["forbid_direct_code_edits_at"] = [
                str(x).strip().upper() for x in forbid_ov if str(x).strip()
            ]
        globs_ov = ov.get("allowed_coordinator_edit_globs")
        if isinstance(globs_ov, list):
            base["allowed_coordinator_edit_globs"] = [
                str(x).strip() for x in globs_ov if str(x).strip()
            ]
        for key in (
            "max_parallel_l1",
            "max_parallel_l2_per_l1",
            "max_workers_per_l2",
            "max_parallel_l3_per_l2",
            "max_subagents_per_l3",
            "l2_direct_edit_soft_limit",
        ):
            if key in ov:
                raw = ov[key]
                if key == "l2_direct_edit_soft_limit":
                    if not isinstance(raw, bool):
                        try:
                            parsed = int(raw)
                            if parsed >= 0:
                                base[key] = parsed
                        except (TypeError, ValueError):
                            pass
                elif raw is None:
                    base[key] = None
                elif not isinstance(raw, bool):
                    try:
                        parsed = int(raw)
                        if parsed == 0:
                            base[key] = None
                        elif parsed >= 1:
                            base[key] = parsed
                    except (TypeError, ValueError):
                        pass
        if "l2_enforce_mode" in ov and isinstance(ov["l2_enforce_mode"], str):
            mode = ov["l2_enforce_mode"].strip().lower()
            if mode in ("off", "nudge", "strict"):
                base["l2_enforce_mode"] = mode
    return base


def _coerce_int_min(val: Any, default: int, minimum: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= minimum else default


def _coerce_float_range(val: Any, default: float, minimum: float, maximum: float) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    if parsed < minimum or parsed > maximum:
        return default
    return parsed


def resolve_supervisor(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized optional v1.4.0 `supervisor` config dict."""
    loaded = cfg if cfg is not None else load_config(cwd)
    base = copy.deepcopy(_FALLBACK_DEFAULTS["supervisor"])
    ov = loaded.get("supervisor")
    if isinstance(ov, dict):
        if "enabled" in ov:
            base["enabled"] = _coerce_bool(ov["enabled"], base["enabled"])
        if "stall_seconds" in ov:
            base["stall_seconds"] = _coerce_int_min(ov["stall_seconds"], base["stall_seconds"], 1)
        if "loop_threshold" in ov:
            base["loop_threshold"] = _coerce_int_min(ov["loop_threshold"], base["loop_threshold"], 1)
        if "max_restarts" in ov:
            base["max_restarts"] = _coerce_int_min(ov["max_restarts"], base["max_restarts"], 0)
        if "restart_policy" in ov and isinstance(ov["restart_policy"], str):
            pol = ov["restart_policy"].strip().lower()
            if pol in ("one_for_one", "one_for_all", "rest_for_one"):
                base["restart_policy"] = pol
        if "auto_escalate_model" in ov:
            base["auto_escalate_model"] = _coerce_bool(
                ov["auto_escalate_model"], base["auto_escalate_model"]
            )
    return base


def resolve_graveyard(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized optional v1.4.0 `graveyard` config dict."""
    loaded = cfg if cfg is not None else load_config(cwd)
    base = copy.deepcopy(_FALLBACK_DEFAULTS["graveyard"])
    ov = loaded.get("graveyard")
    if isinstance(ov, dict):
        if "enabled" in ov:
            base["enabled"] = _coerce_bool(ov["enabled"], base["enabled"])
        if "path" in ov and isinstance(ov["path"], str) and ov["path"].strip():
            base["path"] = ov["path"].strip()
        if "inject_max_scars" in ov:
            base["inject_max_scars"] = _coerce_int_min(
                ov["inject_max_scars"], base["inject_max_scars"], 0
            )
        if "inject_max_chars" in ov:
            base["inject_max_chars"] = _coerce_int_min(
                ov["inject_max_chars"], base["inject_max_chars"], 0
            )
        if "require_receipt_verified" in ov:
            base["require_receipt_verified"] = _coerce_bool(
                ov["require_receipt_verified"], base["require_receipt_verified"]
            )
    return base


def resolve_contract_lock(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized optional v1.4.0 `contract_lock` config dict."""
    loaded = cfg if cfg is not None else load_config(cwd)
    base = copy.deepcopy(_FALLBACK_DEFAULTS["contract_lock"])
    ov = loaded.get("contract_lock")
    if isinstance(ov, dict):
        if "enabled" in ov:
            base["enabled"] = _coerce_bool(ov["enabled"], base["enabled"])
        if "lockfile" in ov and isinstance(ov["lockfile"], str) and ov["lockfile"].strip():
            base["lockfile"] = ov["lockfile"].strip()
    return base


def resolve_merge_train(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized optional v1.4.0 `merge_train` config dict."""
    loaded = cfg if cfg is not None else load_config(cwd)
    base = copy.deepcopy(_FALLBACK_DEFAULTS["merge_train"])
    ov = loaded.get("merge_train")
    if isinstance(ov, dict):
        if "enabled" in ov:
            base["enabled"] = _coerce_bool(ov["enabled"], base["enabled"])
        if "ast_interface_check" in ov:
            base["ast_interface_check"] = _coerce_bool(
                ov["ast_interface_check"], base["ast_interface_check"]
            )
        if (
            "default_test_cmd" in ov
            and isinstance(ov["default_test_cmd"], str)
            and ov["default_test_cmd"].strip()
        ):
            base["default_test_cmd"] = ov["default_test_cmd"].strip()
    return base


def chain_shell_commands(
    cmds: list[str] | tuple[str, ...],
    *,
    is_windows: bool | None = None,
    shell: str = "auto",
) -> str:
    """Join shell commands with short-circuit failure propagation.

    - Single non-empty command: returns that command stripped.
    - Empty input: returns "".
    - ``shell="powershell"`` (aliases: ``"pwsh"``, ``"ps"``, ``"ps51"``): joins with
      ``"; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; "`` for Windows PowerShell 5.1.
    - ``shell="cmd"``, ``"posix"``, ``"sh"``, ``"bash"``: joins with ``" && "``.
    - ``shell="auto"`` (default): returns ``" && "`` because Python's
      ``subprocess.Popen(..., shell=True)`` (used by ``scripts/merge_train.py``)
      invokes ``cmd.exe`` on Windows and ``/bin/sh`` on POSIX — both of which
      support ``&&`` short-circuiting, whereas ``$LASTEXITCODE`` is a syntax error
      in ``cmd.exe``. Pass ``shell="powershell"`` explicitly when generating
      commands intended for Windows PowerShell 5.1.
    """
    cleaned = [str(c).strip() for c in cmds if str(c).strip()]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    norm_shell = (shell or "auto").strip().lower()
    if norm_shell in ("powershell", "pwsh", "ps", "ps51"):
        return "; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; ".join(cleaned)
    if norm_shell in ("cmd", "posix", "sh", "bash"):
        return " && ".join(cleaned)
    # Default "auto": safe for subprocess shell=True (cmd.exe on Windows, /bin/sh on POSIX).
    _ = os.name == "nt" if is_windows is None else bool(is_windows)
    return " && ".join(cleaned)


def resolve_adaptive_routing(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized optional v1.4.0 `adaptive_routing` config dict."""
    loaded = cfg if cfg is not None else load_config(cwd)
    base = copy.deepcopy(_FALLBACK_DEFAULTS["adaptive_routing"])
    ov = loaded.get("adaptive_routing")
    if isinstance(ov, dict):
        if "mode" in ov and isinstance(ov["mode"], str):
            mode = ov["mode"].strip().lower()
            if mode in ("off", "shadow", "active"):
                base["mode"] = mode
        if (
            "ledger_path" in ov
            and isinstance(ov["ledger_path"], str)
            and ov["ledger_path"].strip()
        ):
            base["ledger_path"] = ov["ledger_path"].strip()
        if "high_risk_threshold" in ov:
            base["high_risk_threshold"] = _coerce_float_range(
                ov["high_risk_threshold"], base["high_risk_threshold"], 0.0, 1.0
            )
        if "min_samples_for_rec" in ov:
            base["min_samples_for_rec"] = _coerce_int_min(
                ov["min_samples_for_rec"], base["min_samples_for_rec"], 1
            )
    return base


def resolve_gears(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return normalized `gears` map preserving built-in defaults and custom user/repo gears."""
    loaded = cfg if cfg is not None else load_config(cwd)
    base = copy.deepcopy(_FALLBACK_DEFAULTS["gears"])
    ov = loaded.get("gears")
    if isinstance(ov, dict):
        for raw_name, raw_def in ov.items():
            name = str(raw_name).strip().lower()
            if not name or not isinstance(raw_def, dict):
                continue
            entry = copy.deepcopy(base.get(name, {}))
            default_rank = entry.get("rank", 50)
            for k, v in raw_def.items():
                if k == "rank":
                    if not isinstance(v, bool):
                        if isinstance(v, int):
                            entry["rank"] = v
                        elif isinstance(v, float) and math.isfinite(v):
                            entry["rank"] = v
                else:
                    entry[k] = copy.deepcopy(v)
            if "rank" not in entry or isinstance(entry["rank"], bool):
                entry["rank"] = default_rank
            base[name] = entry
    return base


def resolve_gear_state(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized `gear_state` dict from the effective merged config."""
    loaded = cfg if cfg is not None else load_config(cwd)
    base = copy.deepcopy(_FALLBACK_DEFAULTS["gear_state"])
    ov = loaded.get("gear_state")
    if isinstance(ov, dict):
        for k, v in ov.items():
            base[k] = copy.deepcopy(v)
        has_active = "active_gear" in ov and isinstance(ov["active_gear"], str) and bool(ov["active_gear"].strip())
        has_default = "default" in ov and isinstance(ov["default"], str) and bool(ov["default"].strip())
        if has_active:
            base["default"] = base["active_gear"]
        elif has_default:
            base["active_gear"] = base["default"]
    return base


def resolve_jev_config(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized `jev` config dict with strict bounds validation."""
    loaded = cfg if cfg is not None else load_config(cwd)
    base = copy.deepcopy(_FALLBACK_DEFAULTS["jev"])
    ov = loaded.get("jev")
    if isinstance(ov, dict):
        if "enabled" in ov:
            base["enabled"] = _coerce_bool(ov["enabled"], base["enabled"])
        if "model" in ov and isinstance(ov["model"], str) and ov["model"].strip():
            base["model"] = ov["model"].strip()
        if "spool_threshold_bytes" in ov:
            raw_spool = ov["spool_threshold_bytes"]
            if isinstance(raw_spool, bool) or not isinstance(raw_spool, int) or raw_spool <= 0:
                raise ConfigError(
                    f"jev.spool_threshold_bytes must be a positive integer, got {raw_spool!r}."
                )
            base["spool_threshold_bytes"] = raw_spool
        if "fail_open" in ov:
            base["fail_open"] = _coerce_bool(ov["fail_open"], base["fail_open"])
        if "allow_shared_cache" in ov:
            base["allow_shared_cache"] = _coerce_bool(
                ov["allow_shared_cache"], base["allow_shared_cache"]
            )
        hooks_ov = ov.get("live_hooks")
        if isinstance(hooks_ov, dict):
            hooks = base["live_hooks"]
            for hk, hv in hooks_ov.items():
                key = str(hk).strip()
                if key:
                    hooks[key] = _coerce_bool(hv, hooks.get(key, False))
        budget_ov = ov.get("budget")
        if isinstance(budget_ov, dict):
            budget = base["budget"]
            if "max_tiles_per_call" in budget_ov:
                budget["max_tiles_per_call"] = _coerce_int_min(
                    budget_ov["max_tiles_per_call"], budget["max_tiles_per_call"], 1
                )
                if budget["max_tiles_per_call"] > 256:
                    budget["max_tiles_per_call"] = 256
            if "max_input_bytes" in budget_ov:
                budget["max_input_bytes"] = _coerce_int_min(
                    budget_ov["max_input_bytes"], budget["max_input_bytes"], 1
                )
                if budget["max_input_bytes"] > 16 * 1024 * 1024:
                    budget["max_input_bytes"] = 16 * 1024 * 1024
            if "timeout_s" in budget_ov:
                budget["timeout_s"] = _coerce_float_range(
                    budget_ov["timeout_s"], budget["timeout_s"], 0.1, 300.0
                )
            if "max_retries" in budget_ov:
                retries = _coerce_int_min(budget_ov["max_retries"], budget["max_retries"], 0)
                budget["max_retries"] = min(retries, 10)
            if "verify_order" in budget_ov:
                budget["verify_order"] = _coerce_bool(
                    budget_ov["verify_order"], budget["verify_order"]
                )
    return base


def resolve_peer_reviewers_config(
    cwd: Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return normalized `peer_reviewers` config dict.

    Merges defaults with `fractalpus.config.json` and `.ops/fractalpus.json`
    (deep-merging nested `codex` and `claude_code` dicts).
    Peer-reviewer models (e.g. `claude-opus-4-6`) are NEVER checked against
    `banned_models`, which only governs local orchestration `models.*` / `gears.*`.
    """
    loaded = cfg if cfg is not None else load_config(cwd)
    base = copy.deepcopy(_FALLBACK_DEFAULTS["peer_reviewers"])
    ov = loaded.get("peer_reviewers")
    if isinstance(ov, dict):
        if "max_passes_per_pr" in ov:
            base["max_passes_per_pr"] = _coerce_int_min(
                ov["max_passes_per_pr"], base["max_passes_per_pr"], 0
            )
        if "auto_leverage_when_enabled" in ov:
            base["auto_leverage_when_enabled"] = _coerce_bool(
                ov["auto_leverage_when_enabled"], base["auto_leverage_when_enabled"]
            )
        for provider in ("codex", "claude_code"):
            prov_ov = ov.get(provider)
            if isinstance(prov_ov, dict):
                prov_base = base[provider]
                if "enabled" in prov_ov:
                    prov_base["enabled"] = _coerce_bool(prov_ov["enabled"], prov_base["enabled"])
                for str_key in ("cli", "default_model", "effort"):
                    if str_key in prov_ov and isinstance(prov_ov[str_key], str) and prov_ov[str_key].strip():
                        prov_base[str_key] = prov_ov[str_key].strip()
    return base


def template_vars(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, str]:
    loaded = cfg if cfg is not None else load_config(cwd)
    models = loaded.get("models") or {}
    sb = resolve_shift_budgets(cwd=cwd, cfg=loaded)
    topo = resolve_topology(cwd=cwd, cfg=loaded)
    bm = loaded.get("banned_models") or {}
    univ_banned = ", ".join(str(x) for x in (bm.get("universal_substrings") or [])) or "none"
    return {
        "ORG_NAME": str(loaded.get("org_name") or "Fractalpus"),
        "MODEL_L0": resolve_model("l0", cfg=loaded),
        "MODEL_L1": resolve_model("l1", cfg=loaded),
        "MODEL_L2": resolve_model("l2", cfg=loaded),
        "MODEL_L3": resolve_model("l3", cfg=loaded),
        "MODEL_L3_SUBAGENT": resolve_model("l3_subagent", cfg=loaded),
        "MODEL_WORKER": resolve_model("worker", cfg=loaded),
        "MODEL_SUBAGENT": resolve_model("subagent", cfg=loaded),
        "MODEL_PEER_SNIPER": resolve_model("peer_sniper", cfg=loaded),
        "PEER_SNIPER_EFFORT": str(models.get("peer_sniper_effort") or "high"),
        "BANNED_MODELS": univ_banned,
        "PCP_ROTATION_COMPACTIONS": str(int(sb["pcp_rotation_compactions"])),
        "RED_COMPACTIONS": str(int(sb["red_compactions"])),
        "YELLOW_STEPS": str(int(sb["yellow_steps"])),
        "RED_STEPS": str(int(sb["red_steps"])),
        "MAX_PARALLEL_L1": "unlimited" if not topo.get("max_parallel_l1") else str(int(topo["max_parallel_l1"])),
        "MAX_PARALLEL_L2_PER_L1": "unlimited" if not topo.get("max_parallel_l2_per_l1") else str(int(topo["max_parallel_l2_per_l1"])),
        "MAX_WORKERS_PER_L2": "unlimited" if not topo.get("max_workers_per_l2") else str(int(topo["max_workers_per_l2"])),
        "MAX_PARALLEL_L3_PER_L2": "unlimited" if not topo.get("max_parallel_l3_per_l2") else str(int(topo["max_parallel_l3_per_l2"])),
        "MAX_SUBAGENTS_PER_L3": "unlimited" if not topo.get("max_subagents_per_l3") else str(int(topo["max_subagents_per_l3"])),
    }


def render_template_vars(
    text: str,
    *,
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> str:
    if "{{" not in text:
        return text
    mapping = template_vars(cwd=cwd, cfg=cfg)
    return _TEMPLATE_TOKEN_RE.sub(lambda m: mapping.get(m.group(1), m.group(0)), text)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def assert_not_plugin_config_path(
    target_path: str | Path,
    *,
    cwd: str | Path | None = None,
    plugin_root: Path | None = None,
) -> Path:
    """Reject mutations to the installed plugin config or `.ops/` from outside the plugin repo."""
    target = Path(target_path).expanduser().resolve()
    proot = resolve_plugin_root(plugin_root).resolve()
    cur = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    plugin_cfg = (proot / "fractalpus.config.json").resolve()
    plugin_ops = (proot / ".ops").resolve()
    if (target == plugin_cfg or _is_within(target, plugin_ops)) and not _is_within(cur, proot):
        raise ConfigError(
            f"Refusing to mutate installed plugin path '{target}' from outside the plugin repo ('{cur}'). "
            "Run 'fractalpus init' in your repo to create '.ops/fractalpus.json', "
            "or pass '--config ~/.fractalpus/config.json' (user override)."
        )
    return target


def resolve_writable_config_path(
    *,
    config_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    user_config: bool = False,
    cwd: str | Path | None = None,
    plugin_root: Path | None = None,
) -> Path:
    """Resolve a writable config target path, failing closed instead of mutating plugin defaults."""
    caller_cwd = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    if config_path:
        return assert_not_plugin_config_path(
            config_path,
            cwd=caller_cwd,
            plugin_root=plugin_root,
        )
    if user_config:
        return Path.home() / ".fractalpus" / "config.json"
    base = (
        Path(repo_root).expanduser().resolve()
        if repo_root is not None
        else caller_cwd
    )
    for fname in ("fractalpus.json", "ORG_CONFIG.json"):
        cand = base / ".ops" / fname
        if cand.is_file():
            return assert_not_plugin_config_path(cand, cwd=caller_cwd, plugin_root=plugin_root)
    if repo_root is not None:
        return assert_not_plugin_config_path(
            base / ".ops" / "fractalpus.json",
            cwd=caller_cwd,
            plugin_root=plugin_root,
        )
    raise ConfigError(
        f"No initialized Fractalpus config found under '{base}'. "
        "Run 'fractalpus init' in your repo to create '.ops/fractalpus.json', "
        "or target your user override at '~/.fractalpus/config.json' (--user / --config)."
    )


def resolve_active_gear_models(
    cwd: str | Path | None = None,
    *,
    cfg: dict[str, Any] | None = None,
    plugin_root: Path | None = None,
    slot: str | None = None,
    epic: str | int | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """Resolve active gear metadata and primary model per tier via `gear_shifting.resolve_gear`."""
    loaded = cfg if cfg is not None else load_config(cwd=cwd, plugin_root=plugin_root)
    gear_shifting: Any = None
    _base_dir = Path(__file__).resolve().parent
    try:
        from ._sibling_loader import try_load_sibling_module  # type: ignore[import-not-found]
    except ImportError:
        try:
            from scripts._sibling_loader import try_load_sibling_module  # type: ignore[import-not-found]
        except ImportError:
            try:
                from _sibling_loader import try_load_sibling_module  # type: ignore[import-not-found]
            except ImportError:
                _sl_path = _base_dir / "_sibling_loader.py"
                _sl_spec = importlib.util.spec_from_file_location("_sibling_loader", _sl_path)
                if _sl_spec is None or _sl_spec.loader is None:
                    try_load_sibling_module = None
                else:
                    _sl_mod = importlib.util.module_from_spec(_sl_spec)
                    sys.modules.setdefault("_sibling_loader", _sl_mod)
                    _sl_spec.loader.exec_module(_sl_mod)
                    try_load_sibling_module = _sl_mod.try_load_sibling_module

    if try_load_sibling_module is not None:
        gear_shifting = try_load_sibling_module("gear_shifting", base_dir=_base_dir)

    if gear_shifting is None:
        tiers = ("l0", "l1", "l2", "l3", "worker", "peer_sniper")
        primary = {t: resolve_model(t, cfg=loaded) for t in tiers}
        primary["l3_subagent"] = primary.get("l3", "")
        primary["subagent"] = primary.get("worker", "")
        return {
            "gear": "",
            "scope": "fallback",
            "models": primary,
            "model_buckets": {},
        }

    res = gear_shifting.resolve_gear(loaded, slot=slot, epic=epic, path=path)
    buckets = res.get("models") if isinstance(res.get("models"), dict) else {}
    primary: dict[str, str] = {}
    for tier in ("l0", "l1", "l2", "l3", "worker", "peer_sniper"):
        bucket = buckets.get(tier)
        if isinstance(bucket, list) and bucket and isinstance(bucket[0], str) and bucket[0].strip():
            primary[tier] = bucket[0].strip()
        elif tier == "peer_sniper":
            primary[tier] = ""
        else:
            primary[tier] = resolve_model(tier, cfg=loaded)
    primary["l3_subagent"] = primary.get("l3", "")
    primary["subagent"] = primary.get("worker", "")
    return {
        "gear": res["gear"],
        "scope": res["scope"],
        "models": primary,
        "model_buckets": res["models"],
    }


def _flatten_leaves(data: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """Flatten nested dicts into dotted key -> leaf value pairs."""
    out: dict[str, Any] = {}
    for k, v in data.items():
        path = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, dict) and v:
            out.update(_flatten_leaves(v, path))
        else:
            out[path] = v
    return out


def _apply_layer_diff(
    prev_cfg: dict[str, Any],
    next_cfg: dict[str, Any],
    layer_label: str,
    overrides: dict[str, dict[str, Any]],
) -> None:
    """Record dotted keys whose value changed between prev_cfg and next_cfg."""
    prev_flat = _flatten_leaves(prev_cfg)
    next_flat = _flatten_leaves(next_cfg)
    for key, val in next_flat.items():
        if key not in prev_flat or prev_flat[key] != val:
            base_val = overrides[key]["default"] if key in overrides else prev_flat.get(key)
            overrides[key] = {
                "key": key,
                "layer": layer_label,
                "default": base_val,
                "value": val,
            }


def _env_override_sources() -> list[tuple[str, str, Any]]:
    """Return active env overrides as (dotted_key, env_var_name, raw_value)."""
    found: list[tuple[str, str, Any]] = []
    for tier, env_key in (
        ("l0", "FRACTALPUS_MODEL_L0"),
        ("l1", "FRACTALPUS_MODEL_L1"),
        ("l2", "FRACTALPUS_MODEL_L2"),
        ("l3", "FRACTALPUS_MODEL_L3"),
        ("l3_subagent", "FRACTALPUS_MODEL_L3_SUBAGENT"),
        ("worker", "FRACTALPUS_MODEL_WORKER"),
        ("subagent", "FRACTALPUS_MODEL_SUBAGENT"),
        ("peer_sniper", "FRACTALPUS_MODEL_PEER_SNIPER"),
        ("peer_sniper_effort", "FRACTALPUS_PEER_SNIPER_EFFORT"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            found.append((f"models.{tier}", env_key, val))
    for pk, env_key in (
        ("worktree_root", "FRACTALPUS_WORKTREE_ROOT"),
        ("ops_runtime_dir", "FRACTALPUS_OPS_RUNTIME_DIR"),
        ("current_state_path", "FRACTALPUS_CURRENT_STATE_PATH"),
        ("shifts_dir", "FRACTALPUS_SHIFTS_DIR"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            found.append((f"paths.{pk}", env_key, val))
    gh_repo = os.environ.get("FRACTALPUS_GITHUB_REPO", "").strip()
    if gh_repo:
        found.append(("github.repo", "FRACTALPUS_GITHUB_REPO", gh_repo))
    proj_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    if proj_id:
        found.append(("antigravity_project_id", "ANTIGRAVITY_PROJECT_ID", proj_id))
    return found


def collect_config_overrides(
    cwd: str | Path | None = None,
    *,
    plugin_root: Path | None = None,
    user_config_path: str | Path | None = None,
    explicit_config_path: str | Path | None = None,
    inherit_worktree_config: bool = True,
) -> list[dict[str, Any]]:
    """Return sorted list of config keys overridden above plugin defaults."""
    proot = resolve_plugin_root(plugin_root)
    plugin_defaults = _read_json_dict(proot / "fractalpus.config.json")
    cfg = _deep_merge(_FALLBACK_DEFAULTS, _normalize_legacy_keys(plugin_defaults))
    overrides: dict[str, dict[str, Any]] = {}

    ucfg_paths = [Path(user_config_path)] if user_config_path else _default_user_config_paths()
    for ucfg_path in ucfg_paths:
        ucfg = _read_json_dict(ucfg_path)
        if ucfg:
            nxt = _deep_merge(cfg, _normalize_legacy_keys(ucfg))
            _apply_layer_diff(cfg, nxt, f"user:{ucfg_path}", overrides)
            cfg = nxt

    model_lock_active = _is_model_lock_active(cfg)
    repo_root = find_repo_root(cwd) if cwd is not None else find_repo_root()
    if repo_root is not None:
        should_inherit = inherit_worktree_config and not _is_truthy_env(
            "FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT"
        )
        primary_root = resolve_primary_repo_root(repo_root) if should_inherit else None
        layer_roots: list[tuple[str, Path]] = []
        if primary_root is not None:
            layer_roots.append(("primary-repo", primary_root))
        layer_roots.append(("repo", repo_root))
        for layer_prefix, cur_root in layer_roots:
            ops_dir = cur_root / ".ops"
            for fname in REPO_CONFIG_FILENAMES:
                fpath = ops_dir / fname
                rcfg = _read_json_dict(fpath)
                if rcfg:
                    rcfg_norm = _normalize_legacy_keys(rcfg)
                    rcfg_norm.pop("model_lock", None)
                    if model_lock_active:
                        rcfg_norm = _strip_locked_model_overrides(rcfg_norm)
                    nxt = _deep_merge(cfg, rcfg_norm)
                    _apply_layer_diff(cfg, nxt, f"{layer_prefix}:.ops/{fname}", overrides)
                    cfg = nxt

    exp = Path(explicit_config_path) if explicit_config_path else (
        Path(os.environ["FRACTALPUS_CONFIG"]) if os.environ.get("FRACTALPUS_CONFIG", "").strip() else None
    )
    if exp is not None:
        ecfg = _read_json_dict(exp)
        if ecfg:
            nxt = _deep_merge(cfg, _normalize_legacy_keys(ecfg))
            _apply_layer_diff(cfg, nxt, f"explicit:{exp}", overrides)
            cfg = nxt

    env_nxt = _apply_env_overrides(cfg)
    _apply_layer_diff(cfg, env_nxt, "env", overrides)
    for dotted_key, env_var, _ in _env_override_sources():
        if dotted_key in overrides:
            overrides[dotted_key]["layer"] = f"env:{env_var}"

    return [overrides[k] for k in sorted(overrides)]


def _fmt_value(val: Any) -> str:
    rendered = json.dumps(val, ensure_ascii=False)
    if len(rendered) > 80:
        return rendered[:77] + "..."
    return rendered


def format_config_overrides(overrides: list[dict[str, Any]]) -> str:
    """Format override records into a compact multi-line diagnostic string."""
    if not overrides:
        return "No config overrides active (all values from defaults)."
    lines = [f"Active config overrides ({len(overrides)}):"]
    for item in overrides:
        key = item["key"]
        val = _fmt_value(item["value"])
        default = _fmt_value(item["default"])
        layer = item["layer"]
        lines.append(f"  {key} = {val} (default {default}) [{layer}]")
    return "\n".join(lines)


def _summarize_config(overrides: list[dict[str, Any]], cfg: dict[str, Any]) -> dict[str, Any]:
    gear_state = cfg.get("gear_state") if isinstance(cfg.get("gear_state"), dict) else {}
    github = cfg.get("github") if isinstance(cfg.get("github"), dict) else {}
    models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    layer_prefixes = sorted(
        {
            str(item.get("layer", "")).split(":", 1)[0]
            for item in overrides
            if item.get("layer")
        }
    )
    return {
        "gear": str(gear_state.get("active_gear") or gear_state.get("default") or ""),
        "github_repo": str(github.get("repo", "") or "none"),
        "l0_model": str(models.get("l0", "")),
        "l1_model": str(models.get("l1", "")),
        "l2_model": str(models.get("l2", "")),
        "l3_model": str(models.get("l3", "")),
        "layers": ",".join(layer_prefixes) if layer_prefixes else "defaults",
        "model_lock_active": _is_model_lock_active(cfg),
        "overrides_count": len(overrides),
        "worker_model": str(models.get("worker", "")),
    }


def get_operational_caps(cfg: dict[str, Any] | None = None) -> dict[str, int]:
    """Merge DEFAULT_OPERATIONAL_CAPS with cfg['operational_caps'] and validate positive ints."""
    loaded = cfg if cfg is not None else load_config()
    raw_caps = loaded.get("operational_caps")
    if raw_caps is None:
        raw_caps = {}
    if not isinstance(raw_caps, dict):
        raise ConfigError(f"operational_caps must be a dict, got {type(raw_caps).__name__}")
    merged: dict[str, int] = dict(DEFAULT_OPERATIONAL_CAPS)
    for k, v in raw_caps.items():
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            raise ConfigError(
                f"operational_caps.{k} must be a positive integer, got {v!r}"
            )
        merged[str(k)] = v
    return merged


def validate_constraint_provenance(
    entry: Any,
    *,
    path: str = "provenance",
) -> tuple[list[str], list[str]]:
    """Validate optional constraint provenance metadata.

    Returns (warnings, provenance_issues).
    """
    warnings: list[str] = []
    issues: list[str] = []
    if entry is None:
        return warnings, issues
    if not isinstance(entry, dict):
        msg = f"{path}: provenance must be a dict, got {type(entry).__name__}"
        warnings.append(msg)
        issues.append(msg)
        return warnings, issues

    reason = entry.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        msg = f"{path}: missing required non-empty 'reason'"
        warnings.append(msg)
        issues.append(msg)

    if "introduced_in" in entry and entry["introduced_in"] is not None:
        intro = entry["introduced_in"]
        if not isinstance(intro, str) or not intro.strip():
            msg = f"{path}: 'introduced_in' must be a non-empty string"
            warnings.append(msg)
            issues.append(msg)

    if "expiry" in entry and entry["expiry"] is not None:
        expiry = entry["expiry"]
        if not isinstance(expiry, str) or not expiry.strip():
            msg = f"{path}: 'expiry' must be an ISO date string (YYYY-MM-DD)"
            warnings.append(msg)
            issues.append(msg)
        else:
            try:
                exp_date = datetime.date.fromisoformat(expiry.strip())
                if exp_date < datetime.date.today():
                    msg = f"{path}: provenance expired on {expiry.strip()}"
                    warnings.append(msg)
                    issues.append(msg)
            except ValueError:
                msg = f"{path}: malformed 'expiry' date {expiry!r}"
                warnings.append(msg)
                issues.append(msg)

    if "superseded_by" in entry and entry["superseded_by"] is not None:
        sup = entry["superseded_by"]
        if not isinstance(sup, str):
            msg = f"{path}: 'superseded_by' must be a string"
            warnings.append(msg)
            issues.append(msg)
        elif sup.strip():
            msg = f"{path}: constraint superseded by {sup.strip()!r}"
            warnings.append(msg)
            issues.append(msg)

    return warnings, issues


def validate_effective_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate effective config for model-tier contradictions, provenance, and operational caps."""
    errors: list[str] = []
    warnings: list[str] = []
    contradictions: list[dict[str, Any]] = []
    provenance_issues: list[str] = []

    child_tiers = ("l1", "l2", "l3", "worker", "subagent", "l3_subagent", "peer_sniper")
    all_tiers = ("l0",) + child_tiers

    bm_raw = cfg.get("banned_models")
    check_cfg = cfg
    if isinstance(bm_raw, dict) and isinstance(bm_raw.get("allow_overrides"), dict):
        bm_copy = dict(bm_raw)
        bm_copy["allow_overrides"] = []
        check_cfg = dict(cfg)
        check_cfg["banned_models"] = bm_copy

    def _check_model(path: str, model_val: Any, *, allow_l0: bool) -> None:
        if model_val is None:
            return
        if isinstance(model_val, (list, tuple)):
            for idx, item in enumerate(model_val):
                item_path = f"{path}[{idx}]"
                if item is None:
                    continue
                if isinstance(item, (str, list, tuple)):
                    _check_model(item_path, item, allow_l0=allow_l0)
                else:
                    contradictions.append(
                        {"path": item_path, "model": item, "reason": "invalid_model_type"}
                    )
                    errors.append(
                        f"Invalid model entry at {item_path}: expected string or nested list/tuple, "
                        f"got {type(item).__name__}"
                    )
            return
        if not isinstance(model_val, str) or not model_val.strip():
            return
        banned, matched_sub = is_model_banned(model_val, allow_l0=allow_l0, cfg=check_cfg)
        if banned:
            model_low = model_val.strip().lower()
            if isinstance(bm_raw, dict):
                unbans = [
                    str(u).strip().lower()
                    for u in (bm_raw.get("unban_substrings") or [])
                    if str(u).strip()
                ]
                if not allow_l0:
                    unbans.extend(
                        str(u).strip().lower()
                        for u in (bm_raw.get("child_only_unban_substrings") or [])
                        if str(u).strip()
                    )
                if any(u in model_low for u in unbans):
                    return
                allow_ov = bm_raw.get("allow_overrides")
                if isinstance(allow_ov, dict):
                    base_path = path.split("[", 1)[0]
                    tier_key = base_path.rsplit(".", 1)[-1].strip().lower()
                    allowed_for_tier = allow_ov.get(tier_key)
                    allowed_wild = allow_ov.get("*")
                    candidates: list[Any] = []
                    if isinstance(allowed_for_tier, (list, tuple)):
                        candidates.extend(allowed_for_tier)
                    if isinstance(allowed_wild, (list, tuple)):
                        candidates.extend(allowed_wild)
                    if any(str(m).strip().lower() == model_low for m in candidates):
                        return
            reason = f"banned_substring:{matched_sub}"
            contradictions.append({"path": path, "model": model_val, "reason": reason})
            errors.append(
                f"Contradiction at {path}: model {model_val!r} is banned (matched {matched_sub!r})"
            )

    models = cfg.get("models")
    if isinstance(models, dict):
        _check_model("models.l0", models.get("l0"), allow_l0=True)
        for tier in child_tiers:
            _check_model(f"models.{tier}", models.get(tier), allow_l0=False)

        role_overrides = models.get("role_overrides")
        if isinstance(role_overrides, dict):
            for role, target in role_overrides.items():
                if not isinstance(target, str) or not target.strip():
                    continue
                target_clean = target.strip()
                target_low = target_clean.lower()
                if target_low in all_tiers:
                    resolved = models.get(target_low)
                    _check_model(
                        f"models.role_overrides.{role}",
                        resolved,
                        allow_l0=(target_low == "l0"),
                    )
                else:
                    _check_model(
                        f"models.role_overrides.{role}",
                        target_clean,
                        allow_l0=False,
                    )

    gears = cfg.get("gears")
    if isinstance(gears, dict):
        for gear_name, gear_cfg in gears.items():
            if not isinstance(gear_cfg, dict):
                continue
            gear_models = gear_cfg.get("models")
            if not isinstance(gear_models, dict):
                continue
            for tier_key, tier_val in gear_models.items():
                tier_low = str(tier_key).strip().lower()
                _check_model(
                    f"gears.{gear_name}.models.{tier_key}",
                    tier_val,
                    allow_l0=(tier_low == "l0"),
                )

    # Operational caps validation
    try:
        get_operational_caps(cfg)
    except ConfigError as exc:
        errors.append(str(exc))

    # Provenance validation (top-level, sections, and constraints list)
    if "provenance" in cfg:
        w, pi = validate_constraint_provenance(cfg.get("provenance"), path="provenance")
        warnings.extend(w)
        provenance_issues.extend(pi)

    for sec_name, sec_val in cfg.items():
        if sec_name in ("provenance", "constraints"):
            continue
        if isinstance(sec_val, dict) and "provenance" in sec_val:
            w, pi = validate_constraint_provenance(
                sec_val.get("provenance"),
                path=f"{sec_name}.provenance",
            )
            warnings.extend(w)
            provenance_issues.extend(pi)

    constraints = cfg.get("constraints")
    if isinstance(constraints, list):
        for idx, item in enumerate(constraints):
            if isinstance(item, dict) and "provenance" in item:
                w, pi = validate_constraint_provenance(
                    item.get("provenance"),
                    path=f"constraints[{idx}].provenance",
                )
                warnings.extend(w)
                provenance_issues.extend(pi)

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "contradictions": contradictions,
        "provenance_issues": provenance_issues,
    }


# Repo-specific, machine-local, private, and opt-in keys excluded when comparing
# plugin defaults (`fractalpus.config.json`) against a host repo override (`.ops/fractalpus.json`).
REPO_SPECIFIC_PARITY_EXCLUDED_KEYS: tuple[str, ...] = (
    "$schema",
    "antigravity_project_id",
    "auto_upgrade",
    "banned_models.allow_overrides",
    "banned_models.mode",
    "communication_profile",
    "federation",
    "github.peer_swarms",
    "github.repo",
    "jev.live_hooks",
    "models.peer_sniper_enabled",
    "paths.ops_runtime_dir",
    "paths.shifts_dir",
    "paths.worktree_root",
    "peer_reviewers",
    "planning.require_issue_plan",
    "release_train",
    "shift_budgets.red_age_hours",
    "shift_budgets.yellow_age_hours",
    "standing_authority",
    "topology.allowed_coordinator_edit_globs",
    "topology.direct_l1_cos_ops",
)

CANONICAL_DEFAULT_INVARIANTS: dict[str, Any] = {
    "chief_of_staff.default_model_tier": "l1",
    "embedded_llm.fast_provider_sort": "price",
    "evolution.sleep_autophagy": False,
    "pr_verify_gate.require_create_receipt": False,
    "pr_verify_gate.require_merge_receipt": False,
    "shift_budgets.max_current_chars": 8192,
    "shift_budgets.max_pcp_chars": 16384,
    "shift_budgets.max_pins_block_chars": 3200,
    "shift_budgets.max_single_pin_chars": 800,
    "shift_budgets.pcp_rotation_compactions": 1,
    "shift_budgets.red_compactions": 1,
    "shift_budgets.red_steps": 700,
    "shift_budgets.red_transcript_mb": 2.0,
    "shift_budgets.red_turns": 280,
    "shift_budgets.yellow_steps": 450,
    "shift_budgets.yellow_transcript_mb": 1.2,
    "shift_budgets.yellow_turns": 180,
    "topology.l2_enforce_mode": "strict",
}


def _get_nested_value(data: dict[str, Any], dotted_key: str) -> tuple[bool, Any]:
    cur: Any = data
    for part in dotted_key.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def _is_parity_excluded(dotted_key: str, excluded_prefixes: tuple[str, ...]) -> bool:
    for prefix in excluded_prefixes:
        if dotted_key == prefix or dotted_key.startswith(prefix + "."):
            return True
    return False


def _flatten_shared_leaves(
    default_cfg: dict[str, Any],
    reference_cfg: dict[str, Any],
    excluded_prefixes: tuple[str, ...],
    prefix: str = "",
) -> tuple[list[dict[str, Any]], int, int]:
    drifts: list[dict[str, Any]] = []
    checked = 0
    excluded = 0
    for key in sorted(set(default_cfg.keys()) & set(reference_cfg.keys())):
        dotted = f"{prefix}.{key}" if prefix else key
        if _is_parity_excluded(dotted, excluded_prefixes):
            excluded += 1
            continue
        def_val = default_cfg[key]
        ref_val = reference_cfg[key]
        if isinstance(def_val, dict) and isinstance(ref_val, dict):
            sub_drifts, sub_checked, sub_excluded = _flatten_shared_leaves(
                def_val, ref_val, excluded_prefixes, dotted
            )
            drifts.extend(sub_drifts)
            checked += sub_checked
            excluded += sub_excluded
            continue
        # Skip prose rationale and environment-specific glob extensions inside gear definitions.
        if dotted.startswith("gears.") and (
            dotted.endswith(".rationale")
            or dotted.endswith(".shift_up_when.risk_globs")
            or dotted.endswith(".intelligence_range")
            or dotted.endswith(".models.native_verifier")
        ):
            excluded += 1
            continue
        checked += 1
        if def_val != ref_val:
            drifts.append(
                {
                    "key": dotted,
                    "kind": "reference_drift",
                    "default": def_val,
                    "expected": ref_val,
                }
            )
    return drifts, checked, excluded


def check_config_defaults_parity(
    default_cfg: dict[str, Any],
    reference_cfg: dict[str, Any] | None = None,
    *,
    excluded_prefixes: tuple[str, ...] = REPO_SPECIFIC_PARITY_EXCLUDED_KEYS,
) -> dict[str, Any]:
    """Detect drifted or stale defaults in `fractalpus.config.json`.

    Validates canonical non-repo-specific default invariants (including uncapped
    OpenRouter routing) and, when `reference_cfg` is provided, checks shared
    non-excluded leaf values against the reference config.
    """
    drifts: list[dict[str, Any]] = []
    checked = 0
    excluded = 0

    for dotted, expected in sorted(CANONICAL_DEFAULT_INVARIANTS.items()):
        checked += 1
        found, actual = _get_nested_value(default_cfg, dotted)
        if not found or actual != expected:
            drifts.append(
                {
                    "key": dotted,
                    "kind": "stale_invariant",
                    "default": actual if found else "<missing>",
                    "expected": expected,
                }
            )

    for llm_key in ("embedded_llm.default_model", "embedded_llm.fast_model"):
        checked += 1
        found, actual = _get_nested_value(default_cfg, llm_key)
        if not found or not isinstance(actual, str) or not actual.endswith(":floor"):
            drifts.append(
                {
                    "key": llm_key,
                    "kind": "missing_floor_routing",
                    "default": actual if found else "<missing>",
                    "expected": "*:floor",
                }
            )

    checked += 1
    found_budget, budget_val = _get_nested_value(default_cfg, "embedded_llm.daily_budget_usd")
    if found_budget and (
        isinstance(budget_val, bool)
        or (isinstance(budget_val, (int, float)) and budget_val < 1000.0)
    ):
        drifts.append(
            {
                "key": "embedded_llm.daily_budget_usd",
                "kind": "invented_budget_cap",
                "default": budget_val,
                "expected": ">= 1000.0 (uncapped)",
            }
        )

    if reference_cfg is not None:
        ref_drifts, ref_checked, ref_excluded = _flatten_shared_leaves(
            default_cfg, reference_cfg, excluded_prefixes
        )
        drifts.extend(ref_drifts)
        checked += ref_checked
        excluded += ref_excluded

    return {
        "ok": len(drifts) == 0,
        "drifts": drifts,
        "checked_keys": checked,
        "excluded_count": excluded,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="config_loader",
        description="Inspect Fractalpus configuration resolution and overrides.",
    )
    parser.add_argument(
        "--cwd",
        default=None,
        help="Working directory used to discover repo-level .ops/ configs.",
    )
    parser.add_argument(
        "--show-overrides",
        action="store_true",
        help="Print a compact summary of config keys overridden above defaults.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    parser.add_argument(
        "--check-parity",
        action="store_true",
        help="Validate plugin default config parity invariants and exit non-zero on drift.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit compact sorted JSON when used with --summary or --check-parity.",
    )
    args = parser.parse_args(argv)
    if args.check_parity:
        plugin_root = resolve_plugin_root()
        default_cfg = _read_json_dict(plugin_root / "fractalpus.config.json")
        repo_root = find_repo_root(args.cwd) if args.cwd is not None else find_repo_root()
        ref_cfg: dict[str, Any] | None = None
        if repo_root is not None:
            cand = _read_json_dict(repo_root / ".ops" / "fractalpus.json")
            if cand:
                ref_cfg = cand
        report = check_config_defaults_parity(default_cfg, ref_cfg)
        if args.json:
            emit_summary(report)
        else:
            if report["ok"]:
                print(
                    f"PASS: config defaults parity clean "
                    f"(checked={report['checked_keys']}, excluded={report['excluded_count']})"
                )
            else:
                print(f"FAIL: config defaults parity drift ({len(report['drifts'])} issue(s)):")
                for d in report["drifts"]:
                    print(
                        f"  [{d['kind']}] {d['key']}: "
                        f"default={d['default']!r} expected={d['expected']!r}"
                    )
        return 0 if report["ok"] else 1
    if args.summary:
        cfg = load_config(cwd=args.cwd)
        overrides = collect_config_overrides(cwd=args.cwd)
        summary = _summarize_config(overrides, cfg)
        if args.json:
            emit_summary(summary)
        else:
            print(" ".join(f"{k}={summary[k]}" for k in sorted(summary)))
        return 0
    if args.show_overrides:
        overrides = collect_config_overrides(cwd=args.cwd)
        print(format_config_overrides(overrides))
        return 0
    parser.print_help()
    return 0


def migrate_repo_config_safe(
    config_path: Path,
    *,
    steps: Any,
    validator: Any = None,
    version_key: str = "schema_version",
    snapshot_path: Path | None = None,
) -> Any:
    """Safely migrate `.ops/fractalpus.json` with atomic write and SHA-384 rollback guard."""
    from fractalpus.security.config_migration_guard import migrate_config_atomic

    return migrate_config_atomic(
        config_path,
        steps=steps,
        validator=validator,
        version_key=version_key,
        snapshot_path=snapshot_path,
    )


if __name__ == "__main__":
    raise SystemExit(main())
