"""Dynamic emergent interview and execution-spec builder for ``model-gearing``."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.skill_prefs.emergent_interview import (
        EmergentInterviewPlan,
        ProjectContext,
    )

MODEL_TIER_KEYS: tuple[str, ...] = (
    "l0",
    "l1",
    "l2",
    "l3",
    "l3_subagent",
    "worker",
    "subagent",
    "peer_sniper",
)

INTERVIEW_TIER_KEYS: tuple[str, ...] = (
    "l0",
    "l1",
    "l2",
    "l3",
    "worker",
    "subagent",
    "peer_sniper",
)

PRESET_KEYS: tuple[str, ...] = (
    "auto_cruise",
    "overdrive_frontier",
    "eco_savings",
    "custom",
)

_RECOMMENDED_PREFIX = "(Recommended) "
FOUNDER_GEARING_QUOTE: str = (
    "It's not the size of the model that counts, it's how you use it... "
    "if you have a wicked smahht brain in charge. — Josh Peterson"
)
_MANAGED_START = "<!-- FRACTALPUS:MANAGED:START -->"
_MANAGED_END = "<!-- FRACTALPUS:MANAGED:END -->"
_TRUTHY_STRINGS = frozenset({"1", "true", "yes", "y", "on", "enabled", "enable", "auto"})
_FALSY_STRINGS = frozenset({"0", "false", "no", "n", "off", "disabled", "disable", "manual"})
_DEFAULT_GEAR_ORDER: tuple[str, ...] = ("eco", "cruise", "high", "overdrive")


def _find_plugin_root() -> Path:
    here = Path(__file__).resolve()
    for candidate in (here.parents[2], here.parents[1] / "_plugin_root"):
        if (candidate / "fractalpus.config.json").is_file():
            return candidate
    try:
        from fractalpus._paths import get_plugin_root

        return get_plugin_root()
    except Exception:  # noqa: BLE001
        return here.parents[2]


def _load_script_module(name: str, plugin_root: Path | None = None) -> Any | None:
    root = plugin_root or _find_plugin_root()
    script_path = root / "scripts" / f"{name}.py"
    if not script_path.is_file():
        return None
    mod_name = f"_fractalpus_mg_{name}"
    try:
        spec = importlib.util.spec_from_file_location(mod_name, str(script_path))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001
        return None


def _get_canonical_recommended_preset(plugin_root: Path | None = None) -> dict[str, str]:
    """Return the canonical $20-plan recommended preset derived from config_loader or fractalpus.config.json."""
    root = plugin_root or _find_plugin_root()
    cl_mod = _load_script_module("config_loader", plugin_root=root)
    if cl_mod is not None:
        neon_high = getattr(cl_mod, "MODEL_SLUG_GEMINI_4_NEON_HIGH", None)
        helium_medium = getattr(cl_mod, "MODEL_SLUG_GEMINI_HELIUM_MEDIUM", None)
        helium_low = getattr(cl_mod, "MODEL_SLUG_GEMINI_HELIUM_LOW", None)
        if neon_high and helium_medium and helium_low:
            return {
                "l0": str(neon_high),
                "l1": str(helium_medium),
                "l2": str(helium_low),
                "l3": str(helium_low),
                "l3_subagent": str(helium_low),
                "worker": str(helium_low),
                "subagent": str(helium_low),
                "peer_sniper": str(helium_low),
            }

    cfg = _read_json_dict(root / "fractalpus.config.json")
    raw_models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    return {
        tier: str(raw_models.get(tier) or "")
        for tier in MODEL_TIER_KEYS
    }


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _load_effective_config_safe(
    repo_root: Path | None = None,
    config_path: Path | None = None,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    p_root = plugin_root or _find_plugin_root()
    cl_mod = _load_script_module("config_loader", plugin_root=p_root)
    if cl_mod is not None and callable(getattr(cl_mod, "load_config", None)):
        try:
            loaded = cl_mod.load_config(
                cwd=repo_root,
                plugin_root=p_root,
                explicit_config_path=config_path,
            )
            if isinstance(loaded, dict):
                return loaded
        except Exception:  # noqa: BLE001, S110
            pass

    cfg: dict[str, Any] = {}
    base_path = p_root / "fractalpus.config.json"
    if base_path.is_file():
        cfg = _read_json_dict(base_path)

    user_env = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    user_path = Path(user_env).expanduser() if user_env else (Path.home() / ".config" / "fractalpus" / "config.json")
    if user_path.is_file():
        cfg = _deep_merge(cfg, _read_json_dict(user_path))

    if repo_root is not None:
        for rel in (".ops/ORG_CONFIG.json", ".ops/fractalpus.json", ".ops/fractalpus.local.json"):
            cand = repo_root / rel
            if cand.is_file():
                cfg = _deep_merge(cfg, _read_json_dict(cand))

    if config_path is not None and config_path.is_file():
        cfg = _deep_merge(cfg, _read_json_dict(config_path))

    return cfg


def _get_banned_lists(cfg: dict[str, Any]) -> dict[str, list[str]]:
    bm = cfg.get("banned_models")
    universal: list[str] = []
    child_only: list[str] = []
    if isinstance(bm, dict):
        universal = [str(s).strip() for s in (bm.get("universal_substrings") or []) if str(s).strip()]
        child_only = [str(s).strip() for s in (bm.get("child_only_substrings") or []) if str(s).strip()]
    elif isinstance(bm, list):
        universal = [str(s).strip() for s in bm if str(s).strip()]

    env_bans = os.environ.get("FRACTALPUS_BANNED_MODELS", "").strip()
    if env_bans:
        seen = {s.lower() for s in universal}
        for item in env_bans.split(","):
            cleaned = item.strip()
            if cleaned and cleaned.lower() not in seen:
                seen.add(cleaned.lower())
                universal.append(cleaned)

    return {
        "universal_substrings": universal,
        "child_only_substrings": child_only,
    }


def _is_model_banned_safe(
    model: str,
    cfg: dict[str, Any],
    *,
    allow_l0: bool,
    cl_mod: Any | None = None,
) -> bool:
    cleaned = str(model or "").strip()
    if not cleaned:
        return True
    low = cleaned.lower()
    env_bans = os.environ.get("FRACTALPUS_BANNED_MODELS", "").strip()
    if env_bans:
        for item in env_bans.split(","):
            sub = item.strip().lower()
            if sub and sub in low:
                return True
    if cl_mod is not None and callable(getattr(cl_mod, "is_model_banned", None)):
        try:
            res = cl_mod.is_model_banned(cleaned, allow_l0=allow_l0, cfg=cfg)
            return bool(res[0]) if isinstance(res, tuple) else bool(res)
        except Exception:  # noqa: BLE001, S110
            pass

    bm = _get_banned_lists(cfg)
    raw_bm = cfg.get("banned_models")
    allow_overrides: set[str] = set()
    if isinstance(raw_bm, dict) and isinstance(raw_bm.get("allow_overrides"), list):
        allow_overrides = {str(s).strip().lower() for s in raw_bm["allow_overrides"] if str(s).strip()}
    for sub in bm["universal_substrings"]:
        if sub.lower() in low:
            return True
    if not allow_l0 and low not in allow_overrides:
        for sub in bm["child_only_substrings"]:
            if sub.lower() in low:
                return True
    return False


def _detect_key_present(repo_root: Path | None, key_name: str) -> bool:
    if os.environ.get(key_name, "").strip():
        return True
    if repo_root is None:
        return False
    env_path = repo_root / ".env"
    if not env_path.is_file():
        return False
    try:
        for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if "=" not in line:
                continue
            name, value = line.split("=", 1)
            if name.strip() == key_name and value.strip().strip("'\""):
                return True
    except OSError:
        return False
    return False


def _extract_models_snapshot(cfg: dict[str, Any]) -> dict[str, str]:
    raw_models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    snapshot: dict[str, str] = {}
    for key in MODEL_TIER_KEYS:
        val = raw_models.get(key)
        if isinstance(val, str) and val.strip():
            snapshot[key] = val.strip()
    if not snapshot.get("l3"):
        fb = snapshot.get("worker") or snapshot.get("l2") or ""
        if fb:
            snapshot["l3"] = fb
    if not snapshot.get("l3_subagent"):
        fb = snapshot.get("subagent") or snapshot.get("worker") or snapshot.get("l3") or ""
        if fb:
            snapshot["l3_subagent"] = fb
    if not snapshot.get("subagent"):
        fb = snapshot.get("l3_subagent") or snapshot.get("worker") or ""
        if fb:
            snapshot["subagent"] = fb
    return snapshot


def _extract_gear_catalog_and_order(
    cfg: dict[str, Any],
    gs_mod: Any | None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    if gs_mod is not None and callable(getattr(gs_mod, "get_gears_catalog", None)):
        try:
            catalog = gs_mod.get_gears_catalog(cfg)
            order = list(gs_mod.get_gear_order(cfg)) if callable(getattr(gs_mod, "get_gear_order", None)) else list(catalog.keys())
            return catalog, order
        except Exception:  # noqa: BLE001, S110
            pass

    raw_gears = cfg.get("gears") if isinstance(cfg.get("gears"), dict) else {}
    catalog = {str(k).strip().lower(): dict(v) for k, v in raw_gears.items() if isinstance(v, dict)}
    order = [g for g in _DEFAULT_GEAR_ORDER if g in catalog]
    for g in catalog:
        if g not in order:
            order.append(g)
    if not order:
        order = list(_DEFAULT_GEAR_ORDER)
    return catalog, order


def resolve_canonical_active_gear(
    cfg: dict[str, Any],
    *,
    gs_mod: Any | None = None,
    slot: str | None = None,
    epic: str | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """Single canonical active-gear resolver backed by ``scripts/gear_shifting.resolve_gear``."""
    mod = gs_mod if gs_mod is not None else _load_script_module("gear_shifting")
    if mod is not None and callable(getattr(mod, "resolve_gear", None)):
        try:
            resolved = mod.resolve_gear(cfg, slot=slot, epic=epic, path=path)
            if isinstance(resolved, dict):
                out = dict(resolved)
                gear_name = str(out.get("gear") or "cruise").strip().lower()
                out["gear"] = gear_name
                out["active_gear"] = gear_name
                return out
        except Exception:  # noqa: BLE001, S110
            pass

    raw_gs = cfg.get("gear_state") if isinstance(cfg.get("gear_state"), dict) else {}
    gear_name = str(raw_gs.get("active_gear") or raw_gs.get("default") or "cruise").strip().lower()
    min_gear = str(raw_gs.get("min_gear") or _DEFAULT_GEAR_ORDER[0]).strip().lower()
    max_gear = str(raw_gs.get("max_gear") or _DEFAULT_GEAR_ORDER[-1]).strip().lower()
    return {
        "gear": gear_name,
        "active_gear": gear_name,
        "min_gear": min_gear,
        "max_gear": max_gear,
        "scope": "org",
        "reason": "fallback",
        "models": {},
    }


def detect_repo_override_notice(
    repo_root: Path | None,
    *,
    scope: str,
) -> str | None:
    """Return a plain-English precedence notice when global scope runs inside a repo with local overrides."""
    if normalize_gearing_scope(scope, default="repo") != "global" or repo_root is None:
        return None
    override_candidates = (
        ".ops/fractalpus.json",
        ".ops/fractalpus.local.json",
        ".ops/ORG_CONFIG.json",
    )
    found = [rel for rel in override_candidates if (repo_root / rel).is_file()]
    if not found:
        return None
    files_str = ", ".join(found)
    return (
        f"Note: {repo_root.name} has repo-local override(s) ({files_str}) "
        "which take priority over global defaults in this repo."
    )


def _extract_gear_state(
    cfg: dict[str, Any],
    gear_order: list[str],
    gs_mod: Any | None,
) -> dict[str, Any]:
    raw_gs = cfg.get("gear_state") if isinstance(cfg.get("gear_state"), dict) else {}
    auto_tx = bool(raw_gs.get("auto_transmission", True))
    parsed_state: dict[str, Any] = {}
    if gs_mod is not None and callable(getattr(gs_mod, "get_gear_state", None)):
        try:
            parsed_state = gs_mod.get_gear_state(cfg)
        except Exception:  # noqa: BLE001
            parsed_state = {}

    canonical = resolve_canonical_active_gear(cfg, gs_mod=gs_mod)
    active_gear = str(
        canonical.get("active_gear")
        or canonical.get("gear")
        or (gear_order[1] if len(gear_order) > 1 else gear_order[0])
    ).strip().lower()
    min_gear = str(
        canonical.get("min_gear")
        or parsed_state.get("min_gear")
        or raw_gs.get("min_gear")
        or gear_order[0]
    ).strip().lower()
    max_gear = str(
        canonical.get("max_gear")
        or parsed_state.get("max_gear")
        or raw_gs.get("max_gear")
        or gear_order[-1]
    ).strip().lower()
    scopes = parsed_state.get("scopes") if isinstance(parsed_state.get("scopes"), dict) else {}

    return {
        "auto_transmission": auto_tx,
        "default": active_gear,
        "active_gear": active_gear,
        "min_gear": min_gear,
        "max_gear": max_gear,
        "scopes": dict(scopes),
    }


def _dedup_preserve(items: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        cleaned = str(raw or "").strip()
        if not cleaned:
            continue
        low = cleaned.lower()
        if low not in seen:
            seen.add(low)
            out.append(cleaned)
    return out


def _derive_candidates_by_tier(
    cfg: dict[str, Any],
    gear_catalog: dict[str, dict[str, Any]],
    current_models: dict[str, str],
    cl_mod: Any | None,
) -> dict[str, list[str]]:
    raw_models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    allowed_l0 = [str(m) for m in (raw_models.get("allowed_l0_models") or []) if str(m).strip()]
    allowed_child = [str(m) for m in (raw_models.get("allowed_child_models") or []) if str(m).strip()]
    allowed_peer = [str(m) for m in (raw_models.get("allowed_peer_sniper_models") or []) if str(m).strip()]

    candidates: dict[str, list[str]] = {}
    for tier in MODEL_TIER_KEYS:
        pool: list[str] = []
        if current_models.get(tier):
            pool.append(current_models[tier])

        if tier == "l0":
            pool.extend(allowed_l0)
        elif tier == "peer_sniper":
            pool.extend(allowed_peer)
        else:
            pool.extend(allowed_child)

        lookup_tier = "l3" if tier == "l3_subagent" else ("worker" if tier == "subagent" else tier)
        for gear_def in gear_catalog.values():
            g_models = gear_def.get("models")
            if isinstance(g_models, dict):
                vals = g_models.get(lookup_tier) or g_models.get(tier) or []
                if isinstance(vals, list):
                    pool.extend(str(m) for m in vals if str(m).strip())
                elif isinstance(vals, str) and vals.strip():
                    pool.append(vals.strip())

        allow_l0 = tier in ("l0", "peer_sniper")
        safe = [
            m
            for m in _dedup_preserve(pool)
            if not _is_model_banned_safe(m, cfg, allow_l0=allow_l0, cl_mod=cl_mod)
        ]
        candidates[tier] = safe

    return candidates


def _normalize_path_key(path: Path) -> str:
    resolved = str(path.resolve())
    return os.path.normcase(resolved) if os.name == "nt" else resolved


def _is_initialized_repo(path: Path) -> bool:
    if not path.is_dir():
        return False
    return (
        (path / ".ops").is_dir()
        or (path / "fractalpus.config.json").is_file()
        or (path / "AGENTS.md").is_file()
    )


def discover_enrolled_repos(
    repo_root: Path | None = None,
    *,
    hub_dir: Path | str | None = None,
) -> list[Path]:
    """Discover existing enrolled repositories from the multi-repo autopilot hub."""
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

    def _add(raw_path: Path | str | None) -> None:
        if raw_path is None:
            return
        text = str(raw_path).strip()
        if not text:
            return
        try:
            candidate = Path(text).expanduser().resolve()
        except (OSError, ValueError):
            return
        if not candidate.is_dir():
            return
        key = _normalize_path_key(candidate)
        if key not in seen:
            seen.add(key)
            out.append(candidate)

    for entry in entries:
        _add(entry.get("repo_dir") or entry.get("repo_root") or entry.get("path"))

    if repo_root is not None:
        try:
            rr = Path(repo_root).expanduser().resolve()
        except (OSError, ValueError):
            rr = None
        if rr is not None and _is_initialized_repo(rr):
            _add(rr)

    return out


def normalize_gearing_scope(raw_scope: Any, default: str = "repo") -> str:
    """Normalize scope values to ``repo``, ``global``, or ``all_enrolled``."""
    cleaned = str(raw_scope or "").strip().lower()
    if cleaned in ("all_enrolled", "all-enrolled", "enrolled"):
        return "all_enrolled"
    if cleaned == "global":
        return "global"
    if cleaned == "repo":
        return "repo"
    return default


def inspect_model_gearing_state(
    repo_root: Path | None = None,
    config_path: Path | None = None,
    *,
    hub_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect effective gearing, model tiers, candidate models, bans, and key readiness."""
    resolved_repo = Path(repo_root).expanduser().resolve() if repo_root is not None else Path.cwd().resolve()
    resolved_cfg_path = Path(config_path).expanduser().resolve() if config_path is not None else None
    plugin_root = _find_plugin_root()
    cl_mod = _load_script_module("config_loader", plugin_root=plugin_root)
    gs_mod = _load_script_module("gear_shifting", plugin_root=plugin_root)

    cfg = _load_effective_config_safe(
        repo_root=resolved_repo,
        config_path=resolved_cfg_path,
        plugin_root=plugin_root,
    )
    gear_catalog, gear_order = _extract_gear_catalog_and_order(cfg, gs_mod)
    gear_state = _extract_gear_state(cfg, gear_order, gs_mod)
    models = _extract_models_snapshot(cfg)
    banned_models = _get_banned_lists(cfg)
    candidates_by_tier = _derive_candidates_by_tier(cfg, gear_catalog, models, cl_mod)
    enrolled = discover_enrolled_repos(resolved_repo, hub_dir=hub_dir)

    agents_md = resolved_repo / "AGENTS.md"
    has_managed_block = False
    if agents_md.is_file():
        try:
            text = agents_md.read_text(encoding="utf-8", errors="replace")
            has_managed_block = _MANAGED_START in text and _MANAGED_END in text
        except OSError:
            has_managed_block = False

    return {
        "repo_root": str(resolved_repo),
        "config_path": str(resolved_cfg_path) if resolved_cfg_path else None,
        "gear_state": gear_state,
        "gear_order": gear_order,
        "gear_catalog": gear_catalog,
        "models": models,
        "banned_models": banned_models,
        "candidates_by_tier": candidates_by_tier,
        "api_keys": {
            "OPENROUTER_API_KEY": _detect_key_present(resolved_repo, "OPENROUTER_API_KEY"),
            "JEV_API_KEY": _detect_key_present(resolved_repo, "JEV_API_KEY"),
        },
        "has_agents_md_managed_block": has_managed_block,
        "agents_md_path": str(agents_md) if agents_md.is_file() else None,
        "enrolled_repos": [str(p) for p in enrolled],
        "enrolled_repo_names": [p.name for p in enrolled],
    }


def _strip_recommended(value: str) -> str:
    text = str(value or "").strip()
    if text.startswith(_RECOMMENDED_PREFIX):
        return text[len(_RECOMMENDED_PREFIX) :].strip()
    return text


def _extract_choice_key(raw: Any, default: str) -> str:
    if raw is None:
        return default
    cleaned = _strip_recommended(str(raw))
    if not cleaned:
        return default
    return cleaned.split("—", 1)[0].split(" ", 1)[0].strip().lower()


def _parse_bool(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return default
    key = _extract_choice_key(raw, "")
    if key in _TRUTHY_STRINGS:
        return True
    if key in _FALSY_STRINGS:
        return False
    return default


def _parse_csv_or_list(raw: Any) -> list[str]:
    if raw is None:
        return []
    items = raw if isinstance(raw, (list, tuple, set)) else [raw]
    out: list[str] = []
    for entry in items:
        for part in str(entry).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def _pick_first_safe(
    candidates: list[str],
    fallback: str,
) -> str:
    return candidates[0] if candidates else fallback


def _resolve_gear_models(
    gear_name: str,
    state: dict[str, Any],
    *,
    prefer_top: bool = False,
) -> dict[str, str]:
    catalog = state["gear_catalog"]
    gear_def = catalog.get(gear_name) if isinstance(catalog, dict) else None
    g_models = gear_def.get("models") if isinstance(gear_def, dict) and isinstance(gear_def.get("models"), dict) else {}
    current = state["models"]
    candidates_by_tier = state["candidates_by_tier"]

    resolved: dict[str, str] = {}
    for tier in MODEL_TIER_KEYS:
        lookup_tier = "l3" if tier == "l3_subagent" else ("worker" if tier == "subagent" else tier)
        tier_list_raw = g_models.get(lookup_tier) or g_models.get(tier) or []
        tier_list = [str(m).strip() for m in tier_list_raw if str(m).strip()] if isinstance(tier_list_raw, list) else []
        safe_candidates = candidates_by_tier.get(tier) or []
        safe_set = {m.lower(): m for m in safe_candidates}

        picked = ""
        for cand in tier_list:
            if cand.lower() in safe_set:
                picked = safe_set[cand.lower()]
                break
        if not picked and prefer_top and safe_candidates:
            picked = safe_candidates[0]
        if not picked:
            picked = current.get(tier) or _pick_first_safe(safe_candidates, "")
        if picked:
            resolved[tier] = picked
    return resolved


def _envelope_options(gear_order: list[str], current_min: str, current_max: str) -> list[str]:
    ordered = gear_order or list(_DEFAULT_GEAR_ORDER)
    pairs: list[tuple[str, str]] = []
    if len(ordered) >= 2:
        pairs.append((ordered[0], ordered[-1]))
        if "high" in ordered:
            pairs.append((ordered[0], "high"))
        if "cruise" in ordered:
            pairs.append((ordered[0], "cruise"))
            pairs.append(("cruise", ordered[-1]))
        if "high" in ordered and ordered[-1] != "high":
            pairs.append(("high", ordered[-1]))
    else:
        pairs.append((ordered[0], ordered[0]))

    current_pair = (current_min, current_max)
    deduped: list[tuple[str, str]] = []
    for pair in [current_pair, *pairs]:
        if pair not in deduped:
            deduped.append(pair)

    labels = [f"{lo}..{hi}" for lo, hi in deduped]
    return [f"{_RECOMMENDED_PREFIX}{labels[0]}", *labels[1:]]


def _tier_options(
    tier: str,
    current_model: str,
    candidates: list[str],
) -> list[str]:
    pool = _dedup_preserve([current_model, *candidates] if current_model else list(candidates))
    if not pool:
        return [f"{_RECOMMENDED_PREFIX}(unchanged)"]
    recommended = current_model if current_model in pool else pool[0]
    rest = [m for m in pool if m != recommended]
    return [f"{_RECOMMENDED_PREFIX}{recommended}", *rest]


def generate_model_gearing_interview(
    context: ProjectContext,
    *,
    prior_answers: dict[str, Any] | None = None,
    repo_root: Path | None = None,
    config_path: Path | None = None,
    hub_dir: Path | str | None = None,
) -> EmergentInterviewPlan:
    """Build Round 1 (10-second Easy Mode) and optional Round 2 (Expandable Power Mode) plan."""
    from fractalpus.skill_prefs.emergent_interview import (
        EmergentInterviewPlan,
        InterviewQuestion,
        InterviewRound,
    )

    state = inspect_model_gearing_state(
        repo_root=repo_root,
        config_path=config_path,
        hub_dir=hub_dir,
    )
    gs = state["gear_state"]
    models = state["models"]
    active_gear = gs["active_gear"]
    auto_label = "auto-shifting on" if gs["auto_transmission"] else "manual gear"
    key_summary_parts = []
    if state["api_keys"]["OPENROUTER_API_KEY"]:
        key_summary_parts.append("OpenRouter ready")
    if state["api_keys"]["JEV_API_KEY"]:
        key_summary_parts.append("Jev ready")
    keys_note = ", ".join(key_summary_parts) if key_summary_parts else "local-only (no API keys set)"

    l0_cur = models.get("l0", "unset")
    l1_cur = models.get("l1", "unset")
    worker_cur = models.get("worker", "unset")

    enrolled_names = list(state.get("enrolled_repo_names") or [])
    enrolled_count = len(enrolled_names)
    if enrolled_count > 0:
        preview_names = ", ".join(enrolled_names[:5])
        if enrolled_count > 5:
            preview_names = f"{preview_names}, +{enrolled_count - 5} more"
        all_enrolled_option = (
            f"all_enrolled — All enrolled repos ({enrolled_count} discovered: {preview_names} — "
            "apply across every enrolled workspace with a per-repo Before -> After summary table)"
        )
        scope_rationale = (
            f"Repo scope isolates changes; global sets user defaults; "
            f"all_enrolled updates {enrolled_count} discovered repo(s) atomically after dry-run review."
        )
    else:
        all_enrolled_option = (
            "all_enrolled — All enrolled repos (0 discovered yet — "
            "pass --target-repo or enroll repos in the hub to preview a per-repo Before -> After summary table)"
        )
        scope_rationale = (
            "Repo scope keeps changes isolated to this project; global applies everywhere; "
            "all_enrolled targets every enrolled workspace once registered in the hub."
        )

    rec_preset = _get_canonical_recommended_preset()
    rec_l0 = rec_preset.get("l0", "unset")
    rec_l1 = rec_preset.get("l1", "unset")
    rec_low = rec_preset.get("worker", "unset")

    round1_questions = [
        InterviewQuestion(
            key="gearing_preset",
            question=(
                f"How should {context.repo_name} gear its models? "
                f"(Current: {active_gear}, {auto_label}, L0={l0_cur}, L1={l1_cur}, worker={worker_cur}; {keys_note})"
            ),
            options=[
                (
                    f"{_RECOMMENDED_PREFIX}auto_cruise — Canonical $20-Plan Ratio "
                    f"(L0={rec_l0}, L1={rec_l1}, L2/L3/worker/subagent/peer_sniper={rec_low}) "
                    f'— "{FOUNDER_GEARING_QUOTE}"'
                ),
                "overdrive_frontier — Overdrive Frontier (top-tier models across coordinators & builders for complex pushes)",
                "eco_savings — Eco Max-Savings (cost-optimized tiers while keeping L0 sharp)",
                "custom — Custom Per-Tier Tuning (open Round 2 Power Mode: per-tier, envelope & ban controls)",
            ],
            is_multi_select=False,
            rationale=f"Grounded in live gear '{active_gear}' ({auto_label}) and {len(state['candidates_by_tier'].get('l1', []))} allowed child models.",
        ),
        InterviewQuestion(
            key="config_scope",
            question="Where should these model gearing settings be saved?",
            options=[
                f"{_RECOMMENDED_PREFIX}repo — This repo only (.ops/fractalpus.json)",
                "global — Global user default (~/.config/fractalpus/config.json)",
                all_enrolled_option,
            ],
            is_multi_select=False,
            rationale=scope_rationale,
        ),
        InterviewQuestion(
            key="refresh_agents_md",
            question=(
                "Refresh the managed model-tier summary in AGENTS.md?"
                if state["has_agents_md_managed_block"]
                else "Refresh AGENTS.md model-tier summary if a managed block is present?"
            ),
            options=[
                f"{_RECOMMENDED_PREFIX}no — Keep AGENTS.md unchanged",
                "yes — Refresh the managed model-tier summary in AGENTS.md (repo / all_enrolled scope)",
            ],
            is_multi_select=False,
            rationale=(
                "Detected a managed FRACTALPUS block in AGENTS.md."
                if state["has_agents_md_managed_block"]
                else "No managed block detected; leaving AGENTS.md untouched by default."
            ),
        ),
    ]

    rounds = [
        InterviewRound(
            round_number=1,
            title=f"Easy Mode (10s) — Model gearing setup for '{context.repo_name}'",
            questions=round1_questions,
        )
    ]

    prior = prior_answers or {}
    preset_choice = _extract_choice_key(prior.get("gearing_preset"), "")
    wants_custom = preset_choice == "custom" or bool(prior.get("custom_tuning"))
    if wants_custom:
        auto_opts = (
            [f"{_RECOMMENDED_PREFIX}enabled — Automatically shift gears within the envelope", "disabled — Lock to the selected active gear"]
            if gs["auto_transmission"]
            else [f"{_RECOMMENDED_PREFIX}disabled — Lock to the selected active gear", "enabled — Automatically shift gears within the envelope"]
        )
        round2_questions: list[InterviewQuestion] = [
            InterviewQuestion(
                key="auto_transmission",
                question="Enable automatic gear shifting based on task complexity?",
                options=auto_opts,
                is_multi_select=False,
                rationale="Controls whether Fractalpus shifts gears automatically inside [min_gear, max_gear].",
            ),
            InterviewQuestion(
                key="gear_envelope",
                question="Which gear envelope [min_gear..max_gear] should be allowed?",
                options=_envelope_options(state["gear_order"], gs["min_gear"], gs["max_gear"]),
                is_multi_select=False,
                rationale=f"Current envelope is [{gs['min_gear']}, {gs['max_gear']}].",
            ),
        ]

        tier_labels = {
            "l0": "L0 (executive lead)",
            "l1": "L1 (domain coordinator)",
            "l2": "L2 (feature lead)",
            "l3": "L3 (execution lead)",
            "worker": "Worker (leaf author/verifier)",
            "subagent": "Subagent (leaf helper)",
            "peer_sniper": "Peer sniper (second-opinion reviewer)",
        }
        for tier in INTERVIEW_TIER_KEYS:
            cands = state["candidates_by_tier"].get(tier) or []
            cur_model = models.get(tier, "")
            round2_questions.append(
                InterviewQuestion(
                    key=f"model_{tier}",
                    question=f"Choose model for {tier_labels[tier]}:",
                    options=_tier_options(tier, cur_model, cands),
                    is_multi_select=False,
                    rationale=f"Dynamically derived from allowed non-banned config models for tier '{tier}'.",
                )
            )

        current_bans = state["banned_models"]["universal_substrings"]
        bans_preview = ", ".join(current_bans[:6]) + ("…" if len(current_bans) > 6 else "")
        round2_questions.append(
            InterviewQuestion(
                key="banned_models_policy",
                question=(
                    f"How should banned-model safety rules be handled? "
                    f"(Current universal bans: {bans_preview or 'none'})"
                ),
                options=[
                    f"{_RECOMMENDED_PREFIX}keep — Keep current banned model rules",
                    "add — Add extra banned substrings (specify via add_banned_substrings)",
                ],
                is_multi_select=False,
                rationale="Banned substrings are always enforced fail-closed across every tier.",
            )
        )

        rounds.append(
            InterviewRound(
                round_number=2,
                title=f"Power Mode — Custom per-tier tuning for '{context.repo_name}'",
                questions=round2_questions,
            )
        )

    return EmergentInterviewPlan(
        skill_name="model-gearing",
        context=context,
        rounds=rounds,
    )


def render_model_gearing_diff(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    target_path: str | Path | None = None,
    scope: str = "repo",
    dry_run: bool = True,
) -> str:
    """Render a plain-English before/after model gearing diff."""
    lines: list[str] = []
    header_mode = "DRY RUN (no files written)" if dry_run else "APPLIED"
    target_label = str(target_path) if target_path else f"{scope} config"
    lines.append(f"Model gearing change plan — {header_mode} ({target_label}):")

    b_gs = before.get("gear_state") if isinstance(before.get("gear_state"), dict) else {}
    a_gs = after.get("gear_state") if isinstance(after.get("gear_state"), dict) else {}
    for label, key in (
        ("Auto-transmission", "auto_transmission"),
        ("Active gear", "active_gear"),
        ("Min gear", "min_gear"),
        ("Max gear", "max_gear"),
    ):
        b_val = b_gs.get(key)
        a_val = a_gs.get(key)
        if b_val != a_val:
            lines.append(f"  - {label}: {b_val} -> {a_val}")

    b_models = before.get("models") if isinstance(before.get("models"), dict) else {}
    a_models = after.get("models") if isinstance(after.get("models"), dict) else {}
    for tier in MODEL_TIER_KEYS:
        b_val = b_models.get(tier, "(unset)")
        a_val = a_models.get(tier, "(unset)")
        if b_val != a_val:
            lines.append(f"  - Tier {tier}: {b_val} -> {a_val}")

    b_bm = before.get("banned_models") if isinstance(before.get("banned_models"), dict) else {}
    a_bm = after.get("banned_models") if isinstance(after.get("banned_models"), dict) else {}
    b_univ = list(b_bm.get("universal_substrings") or [])
    a_univ = list(a_bm.get("universal_substrings") or [])
    if b_univ != a_univ:
        lines.append(f"  - Universal bans: {', '.join(b_univ) or '(none)'} -> {', '.join(a_univ) or '(none)'}")

    if len(lines) == 1:
        lines.append("  - No changes (already matches requested gearing).")

    return "\n".join(lines)


def render_multi_repo_gearing_table(
    target_results: list[dict[str, Any]],
    *,
    dry_run: bool = True,
) -> str:
    """Render a crisp plain-English Markdown per-repo Before -> After summary table."""
    mode_label = "DRY RUN (no files written)" if dry_run else "APPLIED"
    lines: list[str] = [
        f"Multi-repo model gearing summary — {mode_label} ({len(target_results)} repo(s)):",
        "| Repo | Gear (Before -> After) | Envelope | Tier Changes | Status |",
        "| --- | --- | --- | --- | --- |",
    ]
    for item in target_results:
        repo_name = str(item.get("repo_name") or Path(str(item.get("repo_dir") or "")).name or "(unknown)")
        before = item.get("before") if isinstance(item.get("before"), dict) else {}
        after = item.get("after") if isinstance(item.get("after"), dict) else {}
        b_gs = before.get("gear_state") if isinstance(before.get("gear_state"), dict) else {}
        a_gs = after.get("gear_state") if isinstance(after.get("gear_state"), dict) else {}

        b_gear = str(b_gs.get("active_gear") or b_gs.get("default") or "?")
        a_gear = str(a_gs.get("active_gear") or a_gs.get("default") or "?")
        gear_cell = f"{b_gear} -> {a_gear}" if b_gear != a_gear else a_gear

        b_min = str(b_gs.get("min_gear") or "?")
        b_max = str(b_gs.get("max_gear") or "?")
        a_min = str(a_gs.get("min_gear") or "?")
        a_max = str(a_gs.get("max_gear") or "?")
        b_env = f"{b_min}..{b_max}"
        a_env = f"{a_min}..{a_max}"
        env_cell = f"{b_env} -> {a_env}" if b_env != a_env else a_env

        b_models = before.get("models") if isinstance(before.get("models"), dict) else {}
        a_models = after.get("models") if isinstance(after.get("models"), dict) else {}
        tier_deltas: list[str] = []
        for tier in MODEL_TIER_KEYS:
            bv = b_models.get(tier)
            av = a_models.get(tier)
            if bv != av:
                tier_deltas.append(f"{tier}: {bv or '(unset)'} -> {av or '(unset)'}")
        tier_cell = ", ".join(tier_deltas) if tier_deltas else "none"

        diff_lines = item.get("diff_lines")
        has_changes = bool(
            diff_lines
            and not (
                len(diff_lines) == 1
                and str(diff_lines[0]).lower().startswith("no changes")
            )
        )
        explicit_status = str(item.get("status") or "").strip().lower()
        if explicit_status:
            status_cell = explicit_status
        elif not has_changes:
            status_cell = "unchanged"
        else:
            status_cell = "dry-run" if dry_run else "applied"

        safe_cells = [
            cell.replace("|", "\\|").replace("\n", " ").strip()
            for cell in (repo_name, gear_cell, env_cell, tier_cell, status_cell)
        ]
        lines.append(f"| {' | '.join(safe_cells)} |")

    return "\n".join(lines)


def _compute_diff_lines(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    rendered = render_model_gearing_diff(before, after, dry_run=True)
    return [line.strip()[2:].strip() for line in rendered.splitlines()[1:] if line.strip().startswith("- ")]


def build_model_gearing_execution_spec(
    context: ProjectContext,
    answers: dict[str, Any],
    *,
    repo_root: Path | None = None,
    config_path: Path | None = None,
    hub_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build a deterministic JSON-serializable execution spec for ``model-gearing``."""
    state = inspect_model_gearing_state(
        repo_root=repo_root,
        config_path=config_path,
        hub_dir=hub_dir,
    )
    gear_order = state["gear_order"] or list(_DEFAULT_GEAR_ORDER)
    before_gs = dict(state["gear_state"])
    before_models = dict(state["models"])
    before_bm = {
        "universal_substrings": list(state["banned_models"]["universal_substrings"]),
        "child_only_substrings": list(state["banned_models"]["child_only_substrings"]),
    }

    raw_preset = _extract_choice_key(answers.get("gearing_preset"), "auto_cruise")
    if raw_preset not in PRESET_KEYS:
        raw_preset = "custom" if any(k.startswith("model_") or k in MODEL_TIER_KEYS for k in answers) else "auto_cruise"

    raw_scope = _extract_choice_key(answers.get("config_scope") or answers.get("scope"), "repo")
    scope = normalize_gearing_scope(raw_scope, default="repo")

    refresh_agents_md = _parse_bool(answers.get("refresh_agents_md"), False)

    # Start from current state
    after_gs: dict[str, Any] = {
        "auto_transmission": bool(before_gs["auto_transmission"]),
        "default": str(before_gs["default"]),
        "active_gear": str(before_gs["active_gear"]),
        "min_gear": str(before_gs["min_gear"]),
        "max_gear": str(before_gs["max_gear"]),
    }
    after_models = dict(before_models)

    if raw_preset == "auto_cruise":
        cruise_name = "cruise" if "cruise" in gear_order else gear_order[min(1, len(gear_order) - 1)]
        after_gs["auto_transmission"] = True
        after_gs["default"] = cruise_name
        after_gs["active_gear"] = cruise_name
        after_gs["min_gear"] = gear_order[0]
        after_gs["max_gear"] = gear_order[-1]
        after_models.update(_get_canonical_recommended_preset())
    elif raw_preset == "overdrive_frontier":
        top_gear = "overdrive" if "overdrive" in gear_order else gear_order[-1]
        after_gs["auto_transmission"] = False
        after_gs["default"] = top_gear
        after_gs["active_gear"] = top_gear
        after_gs["min_gear"] = "high" if "high" in gear_order else top_gear
        after_gs["max_gear"] = top_gear
        after_models.update(_resolve_gear_models(top_gear, state, prefer_top=True))
    elif raw_preset == "eco_savings":
        eco_name = "eco" if "eco" in gear_order else gear_order[0]
        high_cap = "high" if "high" in gear_order else (gear_order[1] if len(gear_order) > 1 else eco_name)
        after_gs["auto_transmission"] = True
        after_gs["default"] = eco_name
        after_gs["active_gear"] = eco_name
        after_gs["min_gear"] = eco_name
        after_gs["max_gear"] = high_cap
        after_models.update(_resolve_gear_models(eco_name, state))

    # Preserve existing peer_sniper for non-canonical Easy Mode presets unless explicitly overridden below.
    if raw_preset in ("overdrive_frontier", "eco_savings") and before_models.get("peer_sniper"):
        after_models["peer_sniper"] = before_models["peer_sniper"]

    # Apply explicit gear/transmission overrides (used by custom and flexible callers)
    if "auto_transmission" in answers:
        after_gs["auto_transmission"] = _parse_bool(answers.get("auto_transmission"), after_gs["auto_transmission"])

    raw_envelope = answers.get("gear_envelope")
    if isinstance(raw_envelope, str) and ".." in raw_envelope:
        cleaned_env = _strip_recommended(raw_envelope).split("—", 1)[0].split(" ", 1)[0].strip().lower()
        lo, hi = cleaned_env.split("..", 1)
        if lo.strip():
            after_gs["min_gear"] = lo.strip()
        if hi.strip():
            after_gs["max_gear"] = hi.strip()

    if answers.get("min_gear"):
        after_gs["min_gear"] = _extract_choice_key(answers.get("min_gear"), after_gs["min_gear"])
    if answers.get("max_gear"):
        after_gs["max_gear"] = _extract_choice_key(answers.get("max_gear"), after_gs["max_gear"])
    if answers.get("active_gear") or answers.get("default_gear") or answers.get("gear"):
        chosen_gear = _extract_choice_key(
            answers.get("active_gear") or answers.get("default_gear") or answers.get("gear"),
            after_gs["active_gear"],
        )
        after_gs["active_gear"] = chosen_gear
        after_gs["default"] = chosen_gear

    # Apply explicit per-tier model overrides (model_<tier>, <tier>, or nested models dict)
    nested_models = answers.get("models") if isinstance(answers.get("models"), dict) else {}
    for tier in MODEL_TIER_KEYS:
        raw_val = answers.get(f"model_{tier}")
        if raw_val is None:
            raw_val = answers.get(tier)
        if raw_val is None:
            raw_val = nested_models.get(tier)
        if raw_val is None:
            continue
        cleaned = _strip_recommended(str(raw_val)).split("—", 1)[0].strip()
        if cleaned and cleaned.lower() != "(unchanged)":
            after_models[tier] = cleaned

    # Keep l3_subagent aligned with subagent if only one was explicitly provided
    if (
        ("model_subagent" in answers or "subagent" in answers or "subagent" in nested_models)
        and (
            "model_l3_subagent" not in answers
            and "l3_subagent" not in answers
            and "l3_subagent" not in nested_models
        )
        and after_models.get("subagent")
    ):
        after_models["l3_subagent"] = after_models["subagent"]

    # Banned-model policy updates
    add_universal = _parse_csv_or_list(answers.get("add_banned_substrings") or answers.get("ban"))
    remove_universal = _parse_csv_or_list(answers.get("remove_banned_substrings") or answers.get("unban"))
    ban_mode = str(answers.get("banned_models_mode") or "").strip().lower()
    if not ban_mode:
        ban_mode = "merge" if (add_universal or remove_universal) else "keep"
    if ban_mode not in ("keep", "merge", "replace"):
        ban_mode = "keep"

    after_univ = list(before_bm["universal_substrings"])
    if ban_mode == "replace":
        after_univ = list(add_universal)
    else:
        remove_low = {s.lower() for s in remove_universal}
        if remove_low:
            after_univ = [s for s in after_univ if s.lower() not in remove_low]
        existing_low = {s.lower() for s in after_univ}
        for item in add_universal:
            if item.lower() not in existing_low:
                existing_low.add(item.lower())
                after_univ.append(item)

    after_bm = {
        "universal_substrings": after_univ,
        "child_only_substrings": list(before_bm["child_only_substrings"]),
    }

    before_snapshot = {
        "models": before_models,
        "gear_state": before_gs,
        "banned_models": before_bm,
    }
    after_snapshot = {
        "models": after_models,
        "gear_state": after_gs,
        "banned_models": after_bm,
    }

    diff_lines = _compute_diff_lines(before_snapshot, after_snapshot)
    summary_text = render_model_gearing_diff(
        before_snapshot,
        after_snapshot,
        scope=scope,
        dry_run=True,
    )

    spec_out: dict[str, Any] = {
        "schema_version": "1.0",
        "skill_name": "model-gearing",
        "preset": raw_preset,
        "scope": scope,
        "gear_state": after_gs,
        "models": after_models,
        "banned_models": {
            "mode": ban_mode,
            "add_universal": add_universal,
            "remove_universal": remove_universal,
        },
        "refresh_agents_md": refresh_agents_md,
        "before": before_snapshot,
        "after": after_snapshot,
        "diff_lines": diff_lines,
        "summary_text": summary_text,
        "cli_commands": {
            "dry_run": (
                "fractalpus gear apply-spec --spec-file <spec.json> --scope all_enrolled --dry-run"
                if scope == "all_enrolled"
                else "fractalpus gear apply-spec --spec-file <spec.json> --dry-run"
            ),
            "apply": (
                "fractalpus gear apply-spec --spec-file <spec.json> --scope all_enrolled"
                if scope == "all_enrolled"
                else "fractalpus gear apply-spec --spec-file <spec.json>"
            ),
        },
        "context_summary": context.to_dict(),
        "raw_answers": dict(answers),
    }
    if scope == "all_enrolled":
        spec_out["enrolled_repos"] = list(state.get("enrolled_repos") or [])
    return spec_out
