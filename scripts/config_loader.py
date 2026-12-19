"""Single-source-of-truth configuration loader for Fractalpus (pure Python stdlib).

Merge precedence (lowest -> highest):
  1. Plugin default `<PLUGIN_ROOT>/fractalpus.config.json`
  2. Optional user override `~/.config/fractalpus/config.json` (or `$FRACTALPUS_USER_CONFIG`)
  3. Optional per-repo override `<repo>/.ops/ORG_CONFIG.json` (legacy compat) then `<repo>/.ops/fractalpus.json`
  4. Optional explicit JSON file via `$FRACTALPUS_CONFIG` (or `explicit_config_path`)
  5. Environment variable overrides (`FRACTALPUS_MODEL_*`, `FRACTALPUS_BANNED_MODELS`,
     `FRACTALPUS_WORKTREE_ROOT`, `FRACTALPUS_OPS_RUNTIME_DIR`, `FRACTALPUS_CURRENT_STATE_PATH`,
     `FRACTALPUS_GITHUB_REPO`, `ANTIGRAVITY_PROJECT_ID`)
"""
from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any

REPO_CONFIG_FILENAMES: tuple[str, ...] = ("ORG_CONFIG.json", "fractalpus.json")
_TEMPLATE_TOKEN_RE = re.compile(r"\{\{([A-Z0-9_]+)\}\}")

# Minimal fallback ONLY if plugin fractalpus.config.json is deleted/unreadable.
_FALLBACK_DEFAULTS: dict[str, Any] = {
    "schema_version": "1.0",
    "org_name": "Fractalpus",
    "models": {
        "l0": "gemini-4-neon-high",
        "l1": "gemini-4-neon-medium",
        "l2": "gemini-helium-high",
        "worker": "gemini-helium-medium",
        "subagent": "gemini-helium-medium",
        "peer_sniper": "gpt-6.3-astra",
        "peer_sniper_effort": "high",
        "allowed_l0_models": ["gemini-4-neon-high"],
        "allowed_child_models": [
            "gemini-4-neon-medium",
            "gemini-4-neon-low",
            "gemini-helium-high",
            "gemini-helium-medium",
            "gemini-helium-low",
        ],
        "allowed_peer_sniper_models": ["gpt-6.3-astra"],
        "aliases": {},
    },
    "banned_models": {
        "universal_substrings": [],
        "child_only_substrings": [],
    },
    "shift_budgets": {
        "yellow_steps": 160,
        "red_steps": 280,
        "yellow_age_hours": 4.0,
        "red_age_hours": 8.0,
        "yellow_transcript_mb": 4.0,
        "red_transcript_mb": 10.0,
        "pcp_rotation_compactions": 2,
        "red_compactions": 4,
        "max_pcp_chars": 8192,
        "max_single_pin_chars": 400,
        "max_pins_block_chars": 1600,
        "max_current_chars": 4096,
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
    "github_board": {
        "repo": "",
        "area_labels": [],
        "require_issue_binding": True,
    },
    "peer_swarms": [],
    "safety_rails": {
        "forbidden_path_patterns": [],
        "max_staged_blob_mb": 50,
        "block_force_push": True,
        "block_no_verify": True,
        "block_direct_main_push": True,
        "block_rm_rf_worktree": True,
        "block_kill_by_name": True,
    },
    "antigravity_project_id": "",
}


def resolve_plugin_root(plugin_root: Path | None = None) -> Path:
    if plugin_root is not None:
        return Path(plugin_root)
    env_root = os.environ.get("PLUGIN_ROOT", "").strip()
    if env_root:
        p = Path(env_root)
        if (p / "fractalpus.config.json").is_file() or (p / "pcp").is_dir():
            return p
    return Path(__file__).resolve().parent.parent


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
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

    gh = dict(data.get("github_board") or {}) if isinstance(data.get("github_board"), dict) else {}
    if isinstance(data.get("github_repo"), str) and data["github_repo"].strip():
        gh.setdefault("repo", data["github_repo"].strip())
    if isinstance(data.get("github_area_labels"), list):
        gh.setdefault("area_labels", data["github_area_labels"])
    if gh:
        data["github_board"] = gh

    sr = dict(data.get("safety_rails") or {}) if isinstance(data.get("safety_rails"), dict) else {}
    if isinstance(data.get("forbidden_path_patterns"), list):
        sr.setdefault("forbidden_path_patterns", data["forbidden_path_patterns"])
    if sr:
        data["safety_rails"] = sr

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


def _default_user_config_path() -> Path:
    env_p = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if env_p:
        return Path(env_p)
    return Path.home() / ".config" / "fractalpus" / "config.json"


def _apply_env_overrides(cfg: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(cfg)
    models = out.setdefault("models", {})
    for tier, env_key in (
        ("l0", "FRACTALPUS_MODEL_L0"),
        ("l1", "FRACTALPUS_MODEL_L1"),
        ("l2", "FRACTALPUS_MODEL_L2"),
        ("worker", "FRACTALPUS_MODEL_WORKER"),
        ("subagent", "FRACTALPUS_MODEL_SUBAGENT"),
        ("peer_sniper", "FRACTALPUS_MODEL_PEER_SNIPER"),
        ("peer_sniper_effort", "FRACTALPUS_PEER_SNIPER_EFFORT"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            models[tier] = val

    banned_env = os.environ.get("FRACTALPUS_BANNED_MODELS", "").strip()
    if banned_env:
        extra = [s.strip().lower() for s in banned_env.split(",") if s.strip()]
        bm = out.setdefault("banned_models", {})
        cur = [str(s).lower() for s in (bm.get("universal_substrings") or [])]
        for item in extra:
            if item not in cur:
                cur.append(item)
        bm["universal_substrings"] = cur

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
        out.setdefault("github_board", {})["repo"] = gh_repo

    proj_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    if proj_id:
        out["antigravity_project_id"] = proj_id

    return out


def load_config(
    cwd: str | Path | None = None,
    *,
    plugin_root: Path | None = None,
    user_config_path: str | Path | None = None,
    explicit_config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Load merged Fractalpus config dict."""
    proot = resolve_plugin_root(plugin_root)
    plugin_defaults = _read_json_dict(proot / "fractalpus.config.json")
    cfg = _deep_merge(_FALLBACK_DEFAULTS, _normalize_legacy_keys(plugin_defaults))

    # 2. User-level config (~/.config/fractalpus/config.json)
    ucfg_path = Path(user_config_path) if user_config_path else _default_user_config_path()
    ucfg = _read_json_dict(ucfg_path)
    if ucfg:
        cfg = _deep_merge(cfg, _normalize_legacy_keys(ucfg))

    # 3. Repo-level config (.ops/ORG_CONFIG.json then .ops/fractalpus.json)
    repo_root = find_repo_root(cwd) if cwd is not None else find_repo_root()
    if repo_root is not None:
        ops_dir = repo_root / ".ops"
        for fname in REPO_CONFIG_FILENAMES:
            rcfg = _read_json_dict(ops_dir / fname)
            if rcfg:
                cfg = _deep_merge(cfg, _normalize_legacy_keys(rcfg))

    # 4. Explicit override JSON ($FRACTALPUS_CONFIG or arg)
    exp = Path(explicit_config_path) if explicit_config_path else (
        Path(os.environ["FRACTALPUS_CONFIG"]) if os.environ.get("FRACTALPUS_CONFIG", "").strip() else None
    )
    if exp is not None:
        ecfg = _read_json_dict(exp)
        if ecfg:
            cfg = _deep_merge(cfg, _normalize_legacy_keys(ecfg))

    # 5. Env var overrides
    return _apply_env_overrides(cfg)


def resolve_model_alias(model: str, cfg: dict[str, Any]) -> str:
    aliases = cfg.get("models", {}).get("aliases")
    if isinstance(aliases, dict) and model in aliases and str(aliases[model]).strip():
        return str(aliases[model]).strip()
    return model


def resolve_model(
    tier: str,
    *,
    explicit: str = "",
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> str:
    loaded = cfg if cfg is not None else load_config(cwd)
    if explicit.strip():
        return resolve_model_alias(explicit.strip(), loaded)
    key = tier.strip().lower()
    if key in ("0", "level0", "level-0"):
        key = "l0"
    elif key in ("1", "level1", "level-1"):
        key = "l1"
    elif key in ("2", "level2", "level-2"):
        key = "l2"
    elif key in ("swarm", "swarm_worker", "specialist"):
        key = "worker"
    models = loaded.get("models") or {}
    val = str(models.get(key) or models.get("l2") or "").strip()
    return resolve_model_alias(val, loaded)


def resolve_banned_substrings(
    *,
    allow_l0: bool = False,
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[str, ...]:
    loaded = cfg if cfg is not None else load_config(cwd)
    bm = loaded.get("banned_models") or {}
    univ = [str(s).strip().lower() for s in (bm.get("universal_substrings") or []) if str(s).strip()]
    if allow_l0:
        return tuple(dict.fromkeys(univ))
    child_only = [str(s).strip().lower() for s in (bm.get("child_only_substrings") or []) if str(s).strip()]
    return tuple(dict.fromkeys(univ + child_only))


def is_model_banned(
    model: str,
    *,
    allow_l0: bool = False,
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    low = str(model or "").strip().lower()
    if not low:
        return False, None
    for sub in resolve_banned_substrings(allow_l0=allow_l0, cwd=cwd, cfg=cfg):
        if sub in low:
            return True, sub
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
        base = [str(m).strip() for m in (models.get("allowed_l0_models") or []) if str(m).strip()]
        configured = str(models.get("l0") or "").strip()
        if configured:
            base.append(resolve_model_alias(configured, loaded))
        return frozenset(m for m in base if not is_model_banned(m, allow_l0=True, cfg=loaded)[0])

    base = [str(m).strip() for m in (models.get("allowed_child_models") or []) if str(m).strip()]
    for tier in ("l1", "l2", "worker", "subagent"):
        configured = str(models.get(tier) or "").strip()
        if configured:
            base.append(resolve_model_alias(configured, loaded))
    return frozenset(m for m in base if not is_model_banned(m, allow_l0=False, cfg=loaded)[0])


def resolve_allowed_peer_sniper_models(
    *,
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> frozenset[str]:
    loaded = cfg if cfg is not None else load_config(cwd)
    models = loaded.get("models") or {}
    base = [str(m).strip() for m in (models.get("allowed_peer_sniper_models") or []) if str(m).strip()]
    configured = str(models.get("peer_sniper") or "").strip()
    if configured:
        base.append(resolve_model_alias(configured, loaded))
    return frozenset(base)


def resolve_shift_budgets(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, float]:
    loaded = cfg if cfg is not None else load_config(cwd)
    base = dict(_FALLBACK_DEFAULTS["shift_budgets"])
    ov = loaded.get("shift_budgets")
    if isinstance(ov, dict):
        for k in base:
            if k in ov and isinstance(ov[k], (int, float)) and not isinstance(ov[k], bool):
                base[k] = float(ov[k])
    return base


def resolve_forbidden_patterns(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> list[re.Pattern[str]]:
    loaded = cfg if cfg is not None else load_config(cwd)
    pats = (loaded.get("safety_rails") or {}).get("forbidden_path_patterns") or []
    out: list[re.Pattern[str]] = []
    for p in pats:
        if isinstance(p, str) and p.strip():
            try:
                out.append(re.compile(p, re.IGNORECASE))
            except re.error:
                continue
    return out


def resolve_github_repo(
    explicit: str = "",
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> str:
    if explicit.strip():
        return explicit.strip()
    loaded = cfg if cfg is not None else load_config(cwd)
    return str((loaded.get("github_board") or {}).get("repo") or "").strip()


def resolve_peer_swarms(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    loaded = cfg if cfg is not None else load_config(cwd)
    peers = loaded.get("peer_swarms")
    if not isinstance(peers, list):
        return []
    return [p for p in peers if isinstance(p, dict) and str(p.get("owner_label") or "").strip()]


def template_vars(
    cwd: str | Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, str]:
    loaded = cfg if cfg is not None else load_config(cwd)
    models = loaded.get("models") or {}
    sb = resolve_shift_budgets(cwd=cwd, cfg=loaded)
    bm = loaded.get("banned_models") or {}
    univ_banned = ", ".join(str(x) for x in (bm.get("universal_substrings") or [])) or "none"
    return {
        "ORG_NAME": str(loaded.get("org_name") or "Fractalpus"),
        "MODEL_L0": resolve_model("l0", cfg=loaded),
        "MODEL_L1": resolve_model("l1", cfg=loaded),
        "MODEL_L2": resolve_model("l2", cfg=loaded),
        "MODEL_WORKER": resolve_model("worker", cfg=loaded),
        "MODEL_SUBAGENT": resolve_model("subagent", cfg=loaded),
        "MODEL_PEER_SNIPER": resolve_model("peer_sniper", cfg=loaded),
        "PEER_SNIPER_EFFORT": str(models.get("peer_sniper_effort") or "high"),
        "BANNED_MODELS": univ_banned,
        "PCP_ROTATION_COMPACTIONS": str(int(sb["pcp_rotation_compactions"])),
        "RED_COMPACTIONS": str(int(sb["red_compactions"])),
        "YELLOW_STEPS": str(int(sb["yellow_steps"])),
        "RED_STEPS": str(int(sb["red_steps"])),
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
