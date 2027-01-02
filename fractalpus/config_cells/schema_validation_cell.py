"""Override discovery, schema defaults normalization, section resolvers, and validation."""
from __future__ import annotations

import copy
import datetime
import json
import math
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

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


def coerce_bool(val: Any, default: bool) -> bool:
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


def coerce_int_min(val: Any, default: int, minimum: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = int(val)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= minimum else default


def coerce_float_range(val: Any, default: float, minimum: float, maximum: float) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        parsed = float(val)
    except (TypeError, ValueError):
        return default
    if parsed < minimum or parsed > maximum:
        return default
    return parsed


def _get_effective_cfg(
    facade: Any,
    cwd: str | Path | None,
    cfg: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    if cfg is not None:
        return cfg
    if facade.load_config is getattr(facade, "_ORIG_LOAD_CONFIG", None):
        return facade.load_config_readonly(cwd)
    return facade.load_config(cwd)


def normalize_legacy_keys(facade: Any, raw: dict[str, Any]) -> dict[str, Any]:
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
            data["banned_models"] = facade._normalize_banned_models(data["banned_models"])

    return data


def apply_env_overrides(facade: Any, cfg: dict[str, Any]) -> dict[str, Any]:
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
                raise facade.ConfigError(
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
        out["banned_models"] = facade._apply_banned_models_layer(out.get("banned_models"), bm_layer)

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


def enforce_overlay_invariants(
    facade: Any,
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
    base_bm = facade._normalize_banned_models(base.get("banned_models"))
    merged_bm = facade._normalize_banned_models(out.get("banned_models"))
    floor_univ = facade._union_str_list(
        facade.CANONICAL_UNIVERSAL_BANNED_SUBSTRINGS,
        base_bm.get("universal_substrings"),
        "banned_models.universal_substrings",
    )
    merged_bm["universal_substrings"] = facade._union_str_list(
        floor_univ,
        merged_bm.get("universal_substrings"),
        "banned_models.universal_substrings",
    )
    out["banned_models"] = merged_bm
    return out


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


def resolve_primary_repo_root(facade: Any, repo_root: str | Path) -> Path | None:
    """Resolve the primary repository root for a linked git worktree."""
    try:
        start_path = Path(repo_root).resolve()
        if start_path.is_file():
            start_path = start_path.parent
        root_path = facade.find_repo_root(start_path)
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


def resolve_ops_root(
    facade: Any,
    cwd: str | Path | None = None,
    *,
    filename: str | None = None,
) -> Path:
    """Resolve the canonical `.ops` directory for a repo or linked git worktree."""
    start = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    repo_root = facade.find_repo_root(start) or start
    should_inherit = not facade._is_truthy_env("FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT")
    primary_root = facade.resolve_primary_repo_root(repo_root) if should_inherit else None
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


def is_local_config_gitignored(facade: Any, repo_root: str | Path) -> tuple[bool, str]:
    """Verify `.ops/fractalpus.local.json` is untracked and gitignored (fail-closed)."""
    rel = f".ops/{facade.LOCAL_CONFIG_FILENAME}"
    root = str(repo_root)
    try:
        inside = subprocess.run(
            ["git", "-C", root, "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **facade.windows_silent_subprocess_kwargs(),
        )
        if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
            return False, "not a git repository"
        tracked = subprocess.run(
            ["git", "-C", root, "ls-files", "--error-unmatch", rel],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **facade.windows_silent_subprocess_kwargs(),
        )
        if tracked.returncode == 0:
            return False, f"{rel} is tracked by git"
        ignored = subprocess.run(
            ["git", "-C", root, "check-ignore", "-q", rel],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            **facade.windows_silent_subprocess_kwargs(),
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


def default_user_config_paths() -> list[Path]:
    env_p = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if env_p:
        return [Path(env_p)]
    home = Path.home()
    return [
        home / ".config" / "fractalpus" / "config.json",
        home / ".fractalpus" / "config.json",
    ]


def is_truthy_env(env_key: str) -> bool:
    return os.environ.get(env_key, "").strip().lower() in ("1", "true", "yes", "on")


def resolve_forbidden_patterns(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> list[re.Pattern[str]]:
    loaded: Any = _get_effective_cfg(facade, cwd, cfg)
    sr = loaded.get("safety_rails") if isinstance(loaded, Mapping) else None
    raw_pats = sr.get("forbidden_path_patterns") if isinstance(sr, Mapping) else None
    fallback_floor = facade._FALLBACK_DEFAULTS["safety_rails"]["forbidden_path_patterns"]
    pats = facade._union_pattern_list(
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


def resolve_paths(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, str]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = dict(facade._FALLBACK_DEFAULTS["paths"])
    ov = loaded.get("paths")
    if isinstance(ov, Mapping):
        for k in base:
            if k in ov and ov[k] is not None:
                base[k] = str(ov[k]).strip()
    if facade.is_airgap_mode(loaded):
        root = (
            Path(repo_root)
            if repo_root is not None
            else (Path(cwd) if cwd is not None else Path.cwd())
        )
        ops_dir = root / ".ops"
        base["ops_runtime_dir"] = str(ops_dir)
        base["shifts_dir"] = str(ops_dir / "shifts")
        base["element_store_db"] = str(ops_dir / "element_store.db")
        base["budget_ledger_db"] = str(ops_dir / "budget_ledger.db")
        base["smartscripts_dir"] = str(ops_dir / "smartscripts")
    return base


def resolve_github(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = copy.deepcopy(facade._FALLBACK_DEFAULTS["github"])
    ov = loaded.get("github") if isinstance(loaded.get("github"), Mapping) else {}
    legacy_board = loaded.get("github_board") if isinstance(loaded.get("github_board"), Mapping) else {}

    repo_val = ov.get("repo") if "repo" in ov else legacy_board.get("repo", base["repo"])
    base["repo"] = str(repo_val or "").strip()

    if "enforce_issue_binding" in ov:
        base["enforce_issue_binding"] = coerce_bool(ov["enforce_issue_binding"], True)
    elif "require_issue_binding" in legacy_board:
        base["enforce_issue_binding"] = coerce_bool(legacy_board["require_issue_binding"], True)

    if "require_sub_issues_per_wave" in ov:
        base["require_sub_issues_per_wave"] = coerce_bool(ov["require_sub_issues_per_wave"], True)

    raw_labels = ov.get("labels")
    if isinstance(raw_labels, Mapping):
        labels = copy.deepcopy(base["labels"])
        for grp, items in raw_labels.items():
            if isinstance(items, (list, tuple)):
                labels[str(grp).strip()] = [str(x).strip() for x in items if str(x).strip()]
        base["labels"] = labels

    area_src = (
        ov.get("area_labels")
        if isinstance(ov.get("area_labels"), (list, tuple))
        else legacy_board.get("area_labels")
    )
    if isinstance(area_src, (list, tuple)):
        base["area_labels"] = [
            dict(a) if not isinstance(a, dict) else copy.deepcopy(a)
            for a in area_src
            if isinstance(a, Mapping) and str(a.get("name") or "").strip()
        ]
    else:
        base["area_labels"] = []

    peers_src = ov.get("peer_swarms") if "peer_swarms" in ov else loaded.get("peer_swarms")
    if isinstance(peers_src, (list, tuple)):
        base["peer_swarms"] = [
            dict(p) if not isinstance(p, dict) else copy.deepcopy(p)
            for p in peers_src
            if isinstance(p, Mapping) and str(p.get("owner_label") or "").strip()
        ]
    else:
        base["peer_swarms"] = []
    return base


def resolve_topology(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = copy.deepcopy(facade._FALLBACK_DEFAULTS["topology"])
    ov = loaded.get("topology")
    if isinstance(ov, Mapping):
        fanout_ov = ov.get("fanout_law")
        if isinstance(fanout_ov, Mapping):
            fanout = dict(base["fanout_law"])
            for k, v in fanout_ov.items():
                key = str(k).strip().upper()
                if key in ("L0", "L1", "L2", "L3") and isinstance(v, str) and v.strip():
                    fanout[key] = v.strip()
            base["fanout_law"] = fanout
        if "enforce_topology_hook" in ov:
            base["enforce_topology_hook"] = coerce_bool(
                ov["enforce_topology_hook"], base["enforce_topology_hook"]
            )
        forbid_ov = ov.get("forbid_direct_code_edits_at")
        if isinstance(forbid_ov, (list, tuple)):
            base["forbid_direct_code_edits_at"] = [
                str(x).strip().upper() for x in forbid_ov if str(x).strip()
            ]
        globs_ov = ov.get("allowed_coordinator_edit_globs")
        if isinstance(globs_ov, (list, tuple)):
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


def resolve_supervisor(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = copy.deepcopy(facade._FALLBACK_DEFAULTS["supervisor"])
    ov = loaded.get("supervisor")
    if isinstance(ov, Mapping):
        if "enabled" in ov:
            base["enabled"] = coerce_bool(ov["enabled"], base["enabled"])
        if "stall_seconds" in ov:
            base["stall_seconds"] = coerce_int_min(ov["stall_seconds"], base["stall_seconds"], 1)
        if "loop_threshold" in ov:
            base["loop_threshold"] = coerce_int_min(ov["loop_threshold"], base["loop_threshold"], 1)
        if "max_restarts" in ov:
            base["max_restarts"] = coerce_int_min(ov["max_restarts"], base["max_restarts"], 0)
        if "restart_policy" in ov and isinstance(ov["restart_policy"], str):
            pol = ov["restart_policy"].strip().lower()
            if pol in ("one_for_one", "one_for_all", "rest_for_one"):
                base["restart_policy"] = pol
        if "auto_escalate_model" in ov:
            base["auto_escalate_model"] = coerce_bool(
                ov["auto_escalate_model"], base["auto_escalate_model"]
            )
    return base


def resolve_graveyard(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = copy.deepcopy(facade._FALLBACK_DEFAULTS["graveyard"])
    ov = loaded.get("graveyard")
    if isinstance(ov, Mapping):
        if "enabled" in ov:
            base["enabled"] = coerce_bool(ov["enabled"], base["enabled"])
        if "path" in ov and isinstance(ov["path"], str) and ov["path"].strip():
            base["path"] = ov["path"].strip()
        if "inject_max_scars" in ov:
            base["inject_max_scars"] = coerce_int_min(
                ov["inject_max_scars"], base["inject_max_scars"], 0
            )
        if "inject_max_chars" in ov:
            base["inject_max_chars"] = coerce_int_min(
                ov["inject_max_chars"], base["inject_max_chars"], 0
            )
        if "require_receipt_verified" in ov:
            base["require_receipt_verified"] = coerce_bool(
                ov["require_receipt_verified"], base["require_receipt_verified"]
            )
    return base


def resolve_contract_lock(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = copy.deepcopy(facade._FALLBACK_DEFAULTS["contract_lock"])
    ov = loaded.get("contract_lock")
    if isinstance(ov, Mapping):
        if "enabled" in ov:
            base["enabled"] = coerce_bool(ov["enabled"], base["enabled"])
        if "lockfile" in ov and isinstance(ov["lockfile"], str) and ov["lockfile"].strip():
            base["lockfile"] = ov["lockfile"].strip()
    return base


def resolve_merge_train(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = copy.deepcopy(facade._FALLBACK_DEFAULTS["merge_train"])
    ov = loaded.get("merge_train")
    if isinstance(ov, Mapping):
        if "enabled" in ov:
            base["enabled"] = coerce_bool(ov["enabled"], base["enabled"])
        if "ast_interface_check" in ov:
            base["ast_interface_check"] = coerce_bool(
                ov["ast_interface_check"], base["ast_interface_check"]
            )
        if (
            "default_test_cmd" in ov
            and isinstance(ov["default_test_cmd"], str)
            and ov["default_test_cmd"].strip()
        ):
            base["default_test_cmd"] = ov["default_test_cmd"].strip()
    return base


def resolve_adaptive_routing(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = copy.deepcopy(facade._FALLBACK_DEFAULTS["adaptive_routing"])
    ov = loaded.get("adaptive_routing")
    if isinstance(ov, Mapping):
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
            base["high_risk_threshold"] = coerce_float_range(
                ov["high_risk_threshold"], base["high_risk_threshold"], 0.0, 1.0
            )
        if "min_samples_for_rec" in ov:
            base["min_samples_for_rec"] = coerce_int_min(
                ov["min_samples_for_rec"], base["min_samples_for_rec"], 1
            )
    return base


def resolve_gears(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = copy.deepcopy(facade._FALLBACK_DEFAULTS["gears"])
    ov = loaded.get("gears")
    if isinstance(ov, Mapping):
        for raw_name, raw_def in ov.items():
            name = str(raw_name).strip().lower()
            if not name or not isinstance(raw_def, Mapping):
                continue
            entry = copy.deepcopy(base.get(name, {}))
            default_rank = entry.get("rank", 50)
            for k, v in raw_def.items():
                if k == "rank":
                    if not isinstance(v, bool) and (
                        isinstance(v, int) or (isinstance(v, float) and math.isfinite(v))
                    ):
                        entry["rank"] = v
                else:
                    entry[k] = copy.deepcopy(v)
            if "rank" not in entry or isinstance(entry["rank"], bool):
                entry["rank"] = default_rank
            base[name] = entry
    return base


def resolve_gear_state(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = copy.deepcopy(facade._FALLBACK_DEFAULTS["gear_state"])
    ov = loaded.get("gear_state")
    if isinstance(ov, Mapping):
        for k, v in ov.items():
            base[k] = copy.deepcopy(v)
        has_active = (
            "active_gear" in ov
            and isinstance(ov["active_gear"], str)
            and bool(ov["active_gear"].strip())
        )
        has_default = (
            "default" in ov
            and isinstance(ov["default"], str)
            and bool(ov["default"].strip())
        )
        if has_active:
            base["default"] = base["active_gear"]
        elif has_default:
            base["active_gear"] = base["default"]
    return base


def resolve_jev_config(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = copy.deepcopy(facade._FALLBACK_DEFAULTS["jev"])
    ov = loaded.get("jev")
    if isinstance(ov, Mapping):
        if "enabled" in ov:
            base["enabled"] = coerce_bool(ov["enabled"], base["enabled"])
        if "model" in ov and isinstance(ov["model"], str) and ov["model"].strip():
            base["model"] = ov["model"].strip()
        if "spool_threshold_bytes" in ov:
            raw_spool = ov["spool_threshold_bytes"]
            if isinstance(raw_spool, bool) or not isinstance(raw_spool, int) or raw_spool <= 0:
                raise facade.ConfigError(
                    f"jev.spool_threshold_bytes must be a positive integer, got {raw_spool!r}."
                )
            base["spool_threshold_bytes"] = raw_spool
        if "fail_open" in ov:
            base["fail_open"] = coerce_bool(ov["fail_open"], base["fail_open"])
        if "allow_shared_cache" in ov:
            base["allow_shared_cache"] = coerce_bool(
                ov["allow_shared_cache"], base["allow_shared_cache"]
            )
        hooks_ov = ov.get("live_hooks")
        if isinstance(hooks_ov, Mapping):
            hooks = base["live_hooks"]
            for hk, hv in hooks_ov.items():
                key = str(hk).strip()
                if key:
                    hooks[key] = coerce_bool(hv, hooks.get(key, False))
        budget_ov = ov.get("budget")
        if isinstance(budget_ov, Mapping):
            budget = base["budget"]
            if "max_tiles_per_call" in budget_ov:
                budget["max_tiles_per_call"] = min(
                    coerce_int_min(budget_ov["max_tiles_per_call"], budget["max_tiles_per_call"], 1),
                    256,
                )
            if "max_input_bytes" in budget_ov:
                budget["max_input_bytes"] = min(
                    coerce_int_min(budget_ov["max_input_bytes"], budget["max_input_bytes"], 1),
                    16 * 1024 * 1024,
                )
            if "timeout_s" in budget_ov:
                budget["timeout_s"] = coerce_float_range(
                    budget_ov["timeout_s"], budget["timeout_s"], 0.1, 300.0
                )
            if "max_retries" in budget_ov:
                budget["max_retries"] = min(
                    coerce_int_min(budget_ov["max_retries"], budget["max_retries"], 0),
                    10,
                )
            if "verify_order" in budget_ov:
                budget["verify_order"] = coerce_bool(
                    budget_ov["verify_order"], budget["verify_order"]
                )
    return base


def resolve_peer_reviewers_config(
    facade: Any,
    cwd: Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    base = copy.deepcopy(facade._FALLBACK_DEFAULTS["peer_reviewers"])
    ov = loaded.get("peer_reviewers")
    if isinstance(ov, Mapping):
        if "max_passes_per_pr" in ov:
            base["max_passes_per_pr"] = coerce_int_min(
                ov["max_passes_per_pr"], base["max_passes_per_pr"], 0
            )
        if "auto_leverage_when_enabled" in ov:
            base["auto_leverage_when_enabled"] = coerce_bool(
                ov["auto_leverage_when_enabled"], base["auto_leverage_when_enabled"]
            )
        for provider in ("codex", "claude_code"):
            prov_ov = ov.get(provider)
            if isinstance(prov_ov, Mapping):
                prov_base = base[provider]
                if "enabled" in prov_ov:
                    prov_base["enabled"] = coerce_bool(prov_ov["enabled"], prov_base["enabled"])
                for str_key in ("cli", "default_model", "effort"):
                    if (
                        str_key in prov_ov
                        and isinstance(prov_ov[str_key], str)
                        and prov_ov[str_key].strip()
                    ):
                        prov_base[str_key] = prov_ov[str_key].strip()
    return base


def template_vars(
    facade: Any,
    cwd: str | Path | None = None,
    cfg: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    loaded = _get_effective_cfg(facade, cwd, cfg)
    models = loaded.get("models") or {}
    sb = facade.resolve_shift_budgets(cwd=cwd, cfg=loaded)
    topo = facade.resolve_topology(cwd=cwd, cfg=loaded)
    bm = loaded.get("banned_models") or {}
    univ_banned = ", ".join(str(x) for x in (bm.get("universal_substrings") or [])) or "none"
    return {
        "ORG_NAME": str(loaded.get("org_name") or "Fractalpus"),
        "MODEL_L0": facade.resolve_model("l0", cfg=loaded),
        "MODEL_L1": facade.resolve_model("l1", cfg=loaded),
        "MODEL_L2": facade.resolve_model("l2", cfg=loaded),
        "MODEL_L3": facade.resolve_model("l3", cfg=loaded),
        "MODEL_L3_SUBAGENT": facade.resolve_model("l3_subagent", cfg=loaded),
        "MODEL_WORKER": facade.resolve_model("worker", cfg=loaded),
        "MODEL_SUBAGENT": facade.resolve_model("subagent", cfg=loaded),
        "MODEL_PEER_SNIPER": facade.resolve_model("peer_sniper", cfg=loaded),
        "PEER_SNIPER_EFFORT": str(models.get("peer_sniper_effort") or "high"),
        "BANNED_MODELS": univ_banned,
        "PCP_ROTATION_COMPACTIONS": str(int(sb["pcp_rotation_compactions"])),
        "RED_COMPACTIONS": str(int(sb["red_compactions"])),
        "YELLOW_STEPS": str(int(sb["yellow_steps"])),
        "RED_STEPS": str(int(sb["red_steps"])),
        "MAX_PARALLEL_L1": "unlimited" if not topo.get("max_parallel_l1") else str(int(topo["max_parallel_l1"])),
        "MAX_PARALLEL_L2_PER_L1": (
            "unlimited" if not topo.get("max_parallel_l2_per_l1") else str(int(topo["max_parallel_l2_per_l1"]))
        ),
        "MAX_WORKERS_PER_L2": (
            "unlimited" if not topo.get("max_workers_per_l2") else str(int(topo["max_workers_per_l2"]))
        ),
        "MAX_PARALLEL_L3_PER_L2": (
            "unlimited" if not topo.get("max_parallel_l3_per_l2") else str(int(topo["max_parallel_l3_per_l2"]))
        ),
        "MAX_SUBAGENTS_PER_L3": (
            "unlimited" if not topo.get("max_subagents_per_l3") else str(int(topo["max_subagents_per_l3"]))
        ),
    }


def is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def assert_not_plugin_config_path(
    facade: Any,
    target_path: str | Path,
    *,
    cwd: str | Path | None = None,
    plugin_root: Path | None = None,
) -> Path:
    target = Path(target_path).expanduser().resolve()
    proot = facade.resolve_plugin_root(plugin_root).resolve()
    cur = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    plugin_cfg = (proot / "fractalpus.config.json").resolve()
    plugin_ops = (proot / ".ops").resolve()
    if (target == plugin_cfg or is_within(target, plugin_ops)) and not is_within(cur, proot):
        raise facade.ConfigError(
            f"Refusing to mutate installed plugin path '{target}' from outside the plugin repo ('{cur}'). "
            "Run 'fractalpus init' in your repo to create '.ops/fractalpus.json', "
            "or pass '--config ~/.fractalpus/config.json' (user override)."
        )
    return target


def resolve_writable_config_path(
    facade: Any,
    *,
    config_path: str | Path | None = None,
    repo_root: str | Path | None = None,
    user_config: bool = False,
    cwd: str | Path | None = None,
    plugin_root: Path | None = None,
) -> Path:
    caller_cwd = Path(cwd).expanduser().resolve() if cwd is not None else Path.cwd().resolve()
    if config_path:
        return facade.assert_not_plugin_config_path(
            config_path,
            cwd=caller_cwd,
            plugin_root=plugin_root,
        )
    if user_config:
        return Path.home() / ".fractalpus" / "config.json"
    base = Path(repo_root).expanduser().resolve() if repo_root is not None else caller_cwd
    for fname in ("fractalpus.json", "ORG_CONFIG.json"):
        cand = base / ".ops" / fname
        if cand.is_file():
            return facade.assert_not_plugin_config_path(
                cand, cwd=caller_cwd, plugin_root=plugin_root
            )
    if repo_root is not None:
        return facade.assert_not_plugin_config_path(
            base / ".ops" / "fractalpus.json",
            cwd=caller_cwd,
            plugin_root=plugin_root,
        )
    raise facade.ConfigError(
        f"No initialized Fractalpus config found under '{base}'. "
        "Run 'fractalpus init' in your repo to create '.ops/fractalpus.json', "
        "or target your user override at '~/.fractalpus/config.json' (--user / --config)."
    )


def flatten_leaves(data: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in data.items():
        path = f"{prefix}.{k}" if prefix else str(k)
        if isinstance(v, Mapping) and v:
            out.update(flatten_leaves(v, path))
        else:
            out[path] = v
    return out


def apply_layer_diff(
    prev_cfg: Mapping[str, Any],
    next_cfg: Mapping[str, Any],
    layer_label: str,
    overrides: dict[str, dict[str, Any]],
) -> None:
    prev_flat = flatten_leaves(prev_cfg)
    next_flat = flatten_leaves(next_cfg)
    for key, val in next_flat.items():
        if key not in prev_flat or prev_flat[key] != val:
            base_val = overrides[key]["default"] if key in overrides else prev_flat.get(key)
            overrides[key] = {
                "key": key,
                "layer": layer_label,
                "default": base_val,
                "value": val,
            }


def env_override_sources() -> list[tuple[str, str, Any]]:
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
    facade: Any,
    cwd: str | Path | None = None,
    *,
    plugin_root: Path | None = None,
    user_config_path: str | Path | None = None,
    explicit_config_path: str | Path | None = None,
    inherit_worktree_config: bool = True,
) -> list[dict[str, Any]]:
    proot = facade.resolve_plugin_root(plugin_root)
    plugin_defaults = facade._read_json_dict(proot / "fractalpus.config.json")
    cfg = facade._deep_merge(
        facade._FALLBACK_DEFAULTS,
        facade._normalize_legacy_keys(plugin_defaults),
    )
    overrides: dict[str, dict[str, Any]] = {}

    ucfg_paths = (
        [Path(user_config_path)] if user_config_path else facade._default_user_config_paths()
    )
    for ucfg_path in ucfg_paths:
        ucfg = facade._read_json_dict(ucfg_path)
        if ucfg:
            nxt = facade._deep_merge(cfg, facade._normalize_legacy_keys(ucfg))
            apply_layer_diff(cfg, nxt, f"user:{ucfg_path}", overrides)
            cfg = nxt

    model_lock_active = facade._is_model_lock_active(cfg)
    repo_root = facade.find_repo_root(cwd) if cwd is not None else facade.find_repo_root()
    if repo_root is not None:
        should_inherit = inherit_worktree_config and not facade._is_truthy_env(
            "FRACTALPUS_DISABLE_WORKTREE_CONFIG_INHERIT"
        )
        primary_root = facade.resolve_primary_repo_root(repo_root) if should_inherit else None
        layer_roots: list[tuple[str, Path]] = []
        if primary_root is not None:
            layer_roots.append(("primary-repo", primary_root))
        layer_roots.append(("repo", repo_root))
        for layer_prefix, cur_root in layer_roots:
            ops_dir = cur_root / ".ops"
            for fname in facade.REPO_CONFIG_FILENAMES:
                fpath = ops_dir / fname
                rcfg = facade._read_json_dict(fpath)
                if rcfg:
                    rcfg_norm = facade._normalize_legacy_keys(rcfg)
                    rcfg_norm.pop("model_lock", None)
                    if model_lock_active:
                        rcfg_norm = facade._strip_locked_model_overrides(rcfg_norm)
                    nxt = facade._deep_merge(cfg, rcfg_norm)
                    apply_layer_diff(cfg, nxt, f"{layer_prefix}:.ops/{fname}", overrides)
                    cfg = nxt

    exp = (
        Path(explicit_config_path)
        if explicit_config_path
        else (
            Path(os.environ["FRACTALPUS_CONFIG"])
            if os.environ.get("FRACTALPUS_CONFIG", "").strip()
            else None
        )
    )
    if exp is not None:
        ecfg = facade._read_json_dict(exp)
        if ecfg:
            nxt = facade._deep_merge(cfg, facade._normalize_legacy_keys(ecfg))
            apply_layer_diff(cfg, nxt, f"explicit:{exp}", overrides)
            cfg = nxt

    env_nxt = facade._apply_env_overrides(cfg)
    apply_layer_diff(cfg, env_nxt, "env", overrides)
    for dotted_key, env_var, _ in env_override_sources():
        if dotted_key in overrides:
            overrides[dotted_key]["layer"] = f"env:{env_var}"

    return [overrides[k] for k in sorted(overrides)]


def fmt_value(val: Any) -> str:
    rendered = json.dumps(val, ensure_ascii=False)
    if len(rendered) > 80:
        return rendered[:77] + "..."
    return rendered


def format_config_overrides(overrides: list[dict[str, Any]]) -> str:
    if not overrides:
        return "No config overrides active (all values from defaults)."
    lines = [f"Active config overrides ({len(overrides)}):"]
    for item in overrides:
        key = item["key"]
        val = fmt_value(item["value"])
        default = fmt_value(item["default"])
        layer = item["layer"]
        lines.append(f"  {key} = {val} (default {default}) [{layer}]")
    return "\n".join(lines)


def summarize_config(facade: Any, overrides: list[dict[str, Any]], cfg: Mapping[str, Any]) -> dict[str, Any]:
    gear_state = cfg.get("gear_state") if isinstance(cfg.get("gear_state"), Mapping) else {}
    github = cfg.get("github") if isinstance(cfg.get("github"), Mapping) else {}
    models = cfg.get("models") if isinstance(cfg.get("models"), Mapping) else {}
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
        "model_lock_active": facade._is_model_lock_active(cfg),
        "overrides_count": len(overrides),
        "worker_model": str(models.get("worker", "")),
    }


def get_operational_caps(facade: Any, cfg: Mapping[str, Any] | None = None) -> dict[str, int]:
    loaded = _get_effective_cfg(facade, None, cfg)
    raw_caps = loaded.get("operational_caps")
    if raw_caps is None:
        raw_caps = {}
    if not isinstance(raw_caps, Mapping):
        raise facade.ConfigError(f"operational_caps must be a dict, got {type(raw_caps).__name__}")
    merged: dict[str, int] = dict(facade.DEFAULT_OPERATIONAL_CAPS)
    for k, v in raw_caps.items():
        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
            raise facade.ConfigError(
                f"operational_caps.{k} must be a positive integer, got {v!r}"
            )
        merged[str(k)] = v
    return merged


def validate_constraint_provenance(
    entry: Any,
    *,
    path: str = "provenance",
) -> tuple[list[str], list[str]]:
    warnings: list[str] = []
    issues: list[str] = []
    if entry is None:
        return warnings, issues
    if not isinstance(entry, Mapping):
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


def validate_effective_config(facade: Any, cfg: Mapping[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    contradictions: list[dict[str, Any]] = []
    provenance_issues: list[str] = []

    child_tiers = ("l1", "l2", "l3", "worker", "subagent", "l3_subagent", "peer_sniper")
    all_tiers = ("l0",) + child_tiers

    bm_raw = cfg.get("banned_models")
    check_cfg: Mapping[str, Any] = cfg
    if isinstance(bm_raw, Mapping) and isinstance(bm_raw.get("allow_overrides"), Mapping):
        bm_copy = dict(bm_raw)
        bm_copy["allow_overrides"] = []
        check_copy = dict(cfg)
        check_copy["banned_models"] = bm_copy
        check_cfg = check_copy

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
        banned, matched_sub = facade.is_model_banned(model_val, allow_l0=allow_l0, cfg=check_cfg)
        if banned:
            model_low = model_val.strip().lower()
            if isinstance(bm_raw, Mapping):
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
                if isinstance(allow_ov, Mapping):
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
    if isinstance(models, Mapping):
        _check_model("models.l0", models.get("l0"), allow_l0=True)
        for tier in child_tiers:
            _check_model(f"models.{tier}", models.get(tier), allow_l0=False)
        role_overrides = models.get("role_overrides")
        if isinstance(role_overrides, Mapping):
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
    if isinstance(gears, Mapping):
        for gear_name, gear_cfg in gears.items():
            if not isinstance(gear_cfg, Mapping):
                continue
            gear_models = gear_cfg.get("models")
            if not isinstance(gear_models, Mapping):
                continue
            for tier_key, tier_val in gear_models.items():
                tier_low = str(tier_key).strip().lower()
                _check_model(
                    f"gears.{gear_name}.models.{tier_key}",
                    tier_val,
                    allow_l0=(tier_low == "l0"),
                )

    try:
        facade.get_operational_caps(cfg)
    except facade.ConfigError as exc:
        errors.append(str(exc))

    if "provenance" in cfg:
        w, pi = facade.validate_constraint_provenance(cfg.get("provenance"), path="provenance")
        warnings.extend(w)
        provenance_issues.extend(pi)

    for sec_name, sec_val in cfg.items():
        if sec_name in ("provenance", "constraints"):
            continue
        if isinstance(sec_val, Mapping) and "provenance" in sec_val:
            w, pi = facade.validate_constraint_provenance(
                sec_val.get("provenance"),
                path=f"{sec_name}.provenance",
            )
            warnings.extend(w)
            provenance_issues.extend(pi)

    constraints = cfg.get("constraints")
    if isinstance(constraints, (list, tuple)):
        for idx, item in enumerate(constraints):
            if isinstance(item, Mapping) and "provenance" in item:
                w, pi = facade.validate_constraint_provenance(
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


def get_nested_value(data: Mapping[str, Any], dotted_key: str) -> tuple[bool, Any]:
    cur: Any = data
    for part in dotted_key.split("."):
        if not isinstance(cur, Mapping) or part not in cur:
            return False, None
        cur = cur[part]
    return True, cur


def is_parity_excluded(dotted_key: str, excluded_prefixes: tuple[str, ...]) -> bool:
    for prefix in excluded_prefixes:
        if dotted_key == prefix or dotted_key.startswith(prefix + "."):
            return True
    return False


def flatten_shared_leaves(
    default_cfg: Mapping[str, Any],
    reference_cfg: Mapping[str, Any],
    excluded_prefixes: tuple[str, ...],
    prefix: str = "",
) -> tuple[list[dict[str, Any]], int, int]:
    drifts: list[dict[str, Any]] = []
    checked = 0
    excluded = 0
    for key in sorted(set(default_cfg.keys()) & set(reference_cfg.keys())):
        dotted = f"{prefix}.{key}" if prefix else key
        if is_parity_excluded(dotted, excluded_prefixes):
            excluded += 1
            continue
        def_val = default_cfg[key]
        ref_val = reference_cfg[key]
        if isinstance(def_val, Mapping) and isinstance(ref_val, Mapping):
            sub_drifts, sub_checked, sub_excluded = flatten_shared_leaves(
                def_val, ref_val, excluded_prefixes, dotted
            )
            drifts.extend(sub_drifts)
            checked += sub_checked
            excluded += sub_excluded
            continue
        if dotted.startswith("gears.") and dotted.endswith(
            (
                ".rationale",
                ".shift_up_when.risk_globs",
                ".intelligence_range",
                ".models.native_verifier",
            )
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
    facade: Any,
    default_cfg: Mapping[str, Any],
    reference_cfg: Mapping[str, Any] | None = None,
    *,
    excluded_prefixes: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    excl = (
        excluded_prefixes
        if excluded_prefixes is not None
        else facade.REPO_SPECIFIC_PARITY_EXCLUDED_KEYS
    )
    drifts: list[dict[str, Any]] = []
    checked = 0
    excluded = 0

    for dotted, expected in sorted(facade.CANONICAL_DEFAULT_INVARIANTS.items()):
        checked += 1
        found, actual = get_nested_value(default_cfg, dotted)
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
        found, actual = get_nested_value(default_cfg, llm_key)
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
    found_budget, budget_val = get_nested_value(default_cfg, "embedded_llm.daily_budget_usd")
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
        ref_drifts, ref_checked, ref_excluded = flatten_shared_leaves(
            default_cfg, reference_cfg, excl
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
