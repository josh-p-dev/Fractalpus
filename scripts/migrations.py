"""Idempotent repository & config migration utilities for Fractalpus (pure Python stdlib).

Provides reusable building blocks consumed by `fractalpus upgrade`:
  - `migrate_repo_config(...)`: Non-destructive `.ops/ORG_CONFIG.json` -> `.ops/fractalpus.json`
    normalization, additive-only default backfill, and schema version updates.
  - `migrate_agents_md(...)`: Safe managed-block upgrade for `AGENTS.md` wrapped in
    `AGENTS_MANAGED_START` / `AGENTS_MANAGED_END` markers while preserving 100% of custom rules.
  - `detect_legacy_plugins(...)`: Cross-OS detection of conflicting sibling plugins
    (e.g., `megaultraswarm`) with safe, manual cutover instructions.
  - `run_repo_upgrade(...)`: High-level JSON-serializable orchestrator combining all steps.
"""
from __future__ import annotations

import copy
import datetime as _dt
import importlib.util
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any


def _load_config_loader() -> Any:
    _base_dir = Path(__file__).resolve().parent
    try:
        from ._sibling_loader import load_sibling_module  # type: ignore[import-not-found]
    except ImportError:
        try:
            from scripts._sibling_loader import load_sibling_module  # type: ignore[import-not-found]
        except ImportError:
            try:
                from _sibling_loader import load_sibling_module  # type: ignore[import-not-found]
            except ImportError:
                _sl_mod = sys.modules.get("_sibling_loader")
                if _sl_mod is None:
                    _sl_path = _base_dir / "_sibling_loader.py"
                    _sl_spec = importlib.util.spec_from_file_location("_sibling_loader", _sl_path)
                    if _sl_spec is None or _sl_spec.loader is None:
                        raise ImportError(f"Could not load _sibling_loader from {_sl_path}")
                    _sl_mod = importlib.util.module_from_spec(_sl_spec)
                    sys.modules["_sibling_loader"] = _sl_mod
                    try:
                        _sl_spec.loader.exec_module(_sl_mod)
                    except BaseException:
                        sys.modules.pop("_sibling_loader", None)
                        raise
                load_sibling_module = _sl_mod.load_sibling_module
    return load_sibling_module("config_loader", base_dir=_base_dir)


config_loader = _load_config_loader()

CURRENT_SCHEMA_VERSION: str = "1.0"
V2_SCHEMA_VERSION: str = "2.0"
SUPPORTED_SCHEMA_VERSIONS: tuple[str, ...] = ("1.0", "2.0")

AGENTS_MANAGED_START: str = "<!-- FRACTALPUS:MANAGED:START -->"
AGENTS_MANAGED_END: str = "<!-- FRACTALPUS:MANAGED:END -->"

MODERN_CONFIG_NAME: str = "fractalpus.json"
V1_BACKUP_NAME: str = "fractalpus.json.v1.bak"
LEGACY_CONFIG_NAME: str = "ORG_CONFIG.json"
LEGACY_ARCHIVE_NAME: str = "ORG_CONFIG.json.migrated.bak"

LEGACY_PLUGIN_NAMES: frozenset[str] = frozenset({"megaultraswarm"})
CONFLICTING_PLUGIN_NAMES: frozenset[str] = frozenset({"megaultraswarm", "fractalpus"})

# Top-level sections eligible for additive default backfill into `.ops/fractalpus.json`.
# Deliberately omits relative `$schema` because `.ops/` lives one level below the repo root.
CANONICAL_CONFIG_SECTIONS: tuple[str, ...] = (
    "schema_version",
    "org_name",
    "models",
    "banned_models",
    "adaptive_routing",
    "gear_state",
    "jev",
    "gears",
    "shift_budgets",
    "paths",
    "interactive_defaults",
    "github",
    "safety_rails",
    "topology",
    "adaptive_topology",
    "antigravity_project_id",
)

_DEFAULT_ADAPTIVE_ROUTING: dict[str, Any] = {
    "mode": "active",
    "ledger_path": ".ops/routing_ledger.jsonl",
    "high_risk_threshold": 0.7,
    "min_samples_for_rec": 5,
}

_DEFAULT_GEAR_STATE: dict[str, Any] = {
    "auto_transmission": True,
    "default": "cruise",
    "min_gear": "eco",
    "max_gear": "overdrive",
    "scopes": {},
}

_DEFAULT_JEV: dict[str, Any] = {
    "enabled": True,
    "model": "jev-1.16.0",
    "live_hooks": {
        "route_model": True,
        "done_audit": True,
    },
}

_DEFAULT_GEARS: dict[str, dict[str, Any]] = {
    "eco": {
        "fanout_cap": None,
        "models": {
            "l0": ["gemini-4-neon-xhigh"],
            "l1": ["gemini-4-neon-high", "gemini-helium-high"],
            "l2": ["gemini-helium-medium"],
            "l3": ["gemini-helium-medium"],
            "worker": ["gemini-helium-medium"],
            "peer_sniper": ["gemini-4-neon-medium"],
            "native_verifier": ["gemini-4-neon-high"],
        },
        "intelligence_range": ["medium", "high"],
    },
    "cruise": {
        "fanout_cap": None,
        "models": {
            "l0": ["gemini-4-neon-xhigh"],
            "l1": ["gemini-4-neon-high"],
            "l2": ["gemini-4-neon-medium", "gemini-helium-high"],
            "l3": ["gemini-helium-high", "gemini-helium-medium"],
            "worker": ["gemini-helium-medium"],
            "peer_sniper": ["gemini-4-neon-medium"],
            "native_verifier": ["gemini-4-neon-high"],
        },
        "intelligence_range": ["medium", "high"],
    },
    "high": {
        "fanout_cap": None,
        "models": {
            "l0": ["gemini-4-neon-xhigh"],
            "l1": ["gemini-4-neon-high"],
            "l2": ["gemini-4-neon-medium", "gemini-4-neon-high"],
            "l3": ["gemini-4-neon-low", "gemini-helium-high"],
            "worker": ["gemini-helium-high", "gemini-helium-medium"],
            "peer_sniper": ["gemini-4-neon-high"],
            "native_verifier": ["gemini-4-neon-high"],
        },
        "intelligence_range": ["high", "xhigh"],
    },
    "overdrive": {
        "fanout_cap": None,
        "models": {
            "l0": ["gemini-4-neon-xhigh"],
            "l1": ["gemini-4-neon-high"],
            "l2": ["gemini-4-neon-high"],
            "l3": ["gemini-4-neon-medium"],
            "worker": ["gemini-helium-high"],
            "peer_sniper": ["gemini-4-neon-high"],
            "native_verifier": ["gemini-4-neon-high"],
        },
        "intelligence_range": ["high", "xhigh"],
    },
}

_REV40_LEGACY_MODEL_UPGRADES: dict[str, tuple[str, str]] = {
    "l0": ("gemini-4-neon-high", "gemini-4-neon-xhigh"),
    "l1": ("gemini-helium-high", "gemini-4-neon-high"),
    "l2": ("gemini-helium-medium", "gemini-4-neon-medium"),
    "l3": ("gemini-helium-medium", "gemini-helium-high"),
    "l3_subagent": ("gemini-helium-low", "gemini-helium-medium"),
    "worker": ("gemini-helium-low", "gemini-helium-medium"),
    "subagent": ("gemini-helium-low", "gemini-helium-medium"),
    "peer_sniper": ("gpt-6.3-astra", "gemini-4-neon-medium"),
}

_REV40_LEGACY_ALLOWED_PEER_SNIPER_MODELS: list[str] = ["gpt-6.3-astra"]
_REV40_ALLOWED_PEER_SNIPER_MODELS: list[str] = [
    "gemini-4-neon-low",
    "gemini-4-neon-medium",
    "gemini-4-neon-high",
    "gpt-6.3-astra",
]

_REV40_LEGACY_GEAR_MODEL_UPGRADES: dict[str, dict[str, tuple[list[str], list[str]]]] = {
    "eco": {
        "l0": (["gemini-4-neon-high"], ["gemini-4-neon-xhigh"]),
        "l1": (["gemini-helium-medium"], ["gemini-4-neon-high", "gemini-helium-high"]),
        "l2": (["gemini-helium-low"], ["gemini-helium-medium"]),
        "l3": (["gemini-helium-low"], ["gemini-helium-medium"]),
        "worker": (["gemini-helium-low"], ["gemini-helium-medium"]),
        "native_verifier": (["gemini-helium-medium"], ["gemini-4-neon-high"]),
        "peer_sniper": (["gpt-6.3-astra"], ["gemini-4-neon-medium"]),
    },
    "cruise": {
        "l0": (["gemini-4-neon-high"], ["gemini-4-neon-xhigh"]),
        "l1": (["gemini-helium-high", "gemini-helium-medium"], ["gemini-4-neon-high"]),
        "l2": (["gemini-helium-medium", "gemini-helium-low"], ["gemini-4-neon-medium", "gemini-helium-high"]),
        "l3": (["gemini-helium-low", "gemini-helium-medium"], ["gemini-helium-high", "gemini-helium-medium"]),
        "worker": (["gemini-helium-low"], ["gemini-helium-medium"]),
        "native_verifier": (["gemini-helium-high"], ["gemini-4-neon-high"]),
        "peer_sniper": (["gpt-6.3-astra"], ["gemini-4-neon-medium"]),
    },
    "high": {
        "l0": (["gemini-4-neon-high"], ["gemini-4-neon-xhigh"]),
        "l1": (["gemini-4-neon-high", "gemini-helium-high"], ["gemini-4-neon-high"]),
        "l2": (["gemini-4-neon-low", "gemini-helium-medium"], ["gemini-4-neon-medium", "gemini-4-neon-high"]),
        "l3": (["gemini-helium-medium"], ["gemini-4-neon-low", "gemini-helium-high"]),
        "worker": (["gemini-helium-low"], ["gemini-helium-high", "gemini-helium-medium"]),
        "peer_sniper": (["gpt-6.3-astra"], ["gemini-4-neon-high"]),
    },
    "overdrive": {
        "l0": (["gemini-4-neon-high"], ["gemini-4-neon-xhigh"]),
        "l2": (["gemini-4-neon-low"], ["gemini-4-neon-high"]),
        "l3": (["gemini-helium-medium"], ["gemini-4-neon-medium"]),
        "worker": (["gemini-helium-low"], ["gemini-helium-high"]),
        "peer_sniper": (["gpt-6.3-astra"], ["gemini-4-neon-high"]),
    },
}

_REV40_LEGACY_GEAR_INTELLIGENCE_RANGES: dict[str, tuple[list[str], list[str]]] = {
    "eco": (["low", "medium"], ["medium", "high"]),
    "cruise": (["low", "medium"], ["medium", "high"]),
    "high": (["medium", "high"], ["high", "xhigh"]),
    "overdrive": (["high", "high"], ["high", "xhigh"]),
}

_LEGACY_FANOUT_CAPS: dict[str, int] = {
    "eco": 3,
    "cruise": 5,
    "high": 8,
    "overdrive": 10,
}

_LEGACY_SHIFT_BUDGET_REPLACEMENTS: dict[str, tuple[int | float, int | float]] = {
    "yellow_steps": (160, 3500),
    "red_steps": (280, 4500),
    "yellow_turns": (150, 600),
    "red_turns": (240, 800),
    "yellow_context_pct": (0.65, 0.75),
    "red_context_pct": (0.85, 0.85),
    "yellow_age_hours": (4.0, 8.0),
    "red_age_hours": (8.0, 12.0),
    "yellow_transcript_mb": (4.0, 16.0),
    "red_transcript_mb": (10.0, 24.0),
    "pcp_rotation_compactions": (2, 2),
    "red_compactions": (4, 3),
}

_CANONICAL_SHIFT_BUDGET_75_85: dict[str, Any] = {
    "yellow_steps": 3500,
    "red_steps": 4500,
    "yellow_turns": 600,
    "red_turns": 800,
    "yellow_context_pct": 0.75,
    "red_context_pct": 0.85,
    "context_window_tokens": 1_000_000,
    "context_first_when_tokens_present": True,
    "yellow_age_hours": 8.0,
    "red_age_hours": 12.0,
    "yellow_transcript_mb": 16.0,
    "red_transcript_mb": 24.0,
    "pcp_rotation_compactions": 2,
    "red_compactions": 3,
    "max_pcp_chars": 32768,
    "max_single_pin_chars": 1600,
    "max_pins_block_chars": 6400,
    "max_current_chars": 16384,
}

_REQUIRED_COORDINATOR_EDIT_GLOBS: tuple[str, ...] = (
    "**/implementation_plan.md",
    "**/walkthrough.md",
    "**/.gemini/antigravity/brain/**",
)


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


# Exact legacy shipped defaults eligible for migration to 75%/85% Context-First.
# Never use broad `<=` ceilings: genuine custom user overrides (e.g. red_steps=900,
# pcp_rotation_compactions=1) must remain untouched.
_LEGACY_EXACT_SHIFT_BUDGET_DEFAULTS: dict[str, tuple[float, ...]] = {
    "yellow_context_pct": (0.32, 0.40),
    "red_context_pct": (0.40, 0.50),
    "yellow_turns": (15.0, 150.0),
    "red_turns": (48.0, 175.0, 240.0, 250.0),
    "yellow_steps": (160.0, 900.0),
    "red_steps": (280.0, 1050.0),
    "yellow_transcript_mb": (1.5, 2.0),
    "red_transcript_mb": (2.5, 4.0),
    "red_compactions": (1.0, 4.0),
    "max_pcp_chars": (8192.0, 16384.0),
    "max_current_chars": (4096.0, 8192.0),
    "max_single_pin_chars": (800.0,),
    "max_pins_block_chars": (3200.0,),
}

_LEGACY_EXACT_BY_LEVEL_DEFAULTS: dict[str, tuple[tuple[float, ...], int]] = {
    "yellow_turns": ((15.0, 150.0), 600),
    "red_turns": ((48.0, 175.0, 240.0, 250.0), 800),
    "yellow_steps": ((160.0, 900.0), 3500),
    "red_steps": ((280.0, 1050.0), 4500),
}


def _apply_shift_budget_75_85_migration(
    working: dict[str, Any],
    changes: list[str],
) -> bool:
    """Idempotently migrate exact legacy shift_budgets & coordinator globs to 75%/85% Context-First.

    Preserves any genuine custom user overrides outside exact known legacy defaults,
    and respects ``_pinned: true`` opt-out on ``shift_budgets``, ``by_level.<LVL>``,
    and ``topology``.
    """
    mutated = False
    sb_obj = working.get("shift_budgets")
    if not isinstance(sb_obj, dict):
        sb_obj = {}
        working["shift_budgets"] = sb_obj

    if sb_obj.get("_pinned") is True:
        changes.append("skipped:shift_budgets:pinned")
    else:
        for key, new_val in _CANONICAL_SHIFT_BUDGET_75_85.items():
            if key not in sb_obj:
                sb_obj[key] = new_val
                changes.append(f"added:shift_budgets.{key}")
                mutated = True

        for key, legacy_vals in _LEGACY_EXACT_SHIFT_BUDGET_DEFAULTS.items():
            old_val = sb_obj.get(key)
            new_val = _CANONICAL_SHIFT_BUDGET_75_85[key]
            if (
                _is_num(old_val)
                and any(float(old_val) == legacy for legacy in legacy_vals)
                and old_val != new_val
            ):
                sb_obj[key] = new_val
                changes.append(f"updated:shift_budgets.{key}:{old_val}->{new_val}")
                mutated = True

        by_level = sb_obj.get("by_level")
        if isinstance(by_level, dict):
            for lvl, tier_cfg in list(by_level.items()):
                if not isinstance(tier_cfg, dict):
                    continue
                if tier_cfg.get("_pinned") is True:
                    changes.append(f"skipped:shift_budgets.by_level.{lvl}:pinned")
                    continue
                for key, (legacy_vals, new_val) in _LEGACY_EXACT_BY_LEVEL_DEFAULTS.items():
                    old_val = tier_cfg.get(key)
                    if (
                        _is_num(old_val)
                        and any(float(old_val) == legacy for legacy in legacy_vals)
                        and old_val != new_val
                    ):
                        tier_cfg[key] = new_val
                        changes.append(
                            f"updated:shift_budgets.by_level.{lvl}.{key}:{old_val}->{new_val}"
                        )
                        mutated = True

    topo_obj = working.get("topology")
    if isinstance(topo_obj, dict):
        if topo_obj.get("_pinned") is True:
            changes.append("skipped:topology:pinned")
        else:
            globs = topo_obj.get("allowed_coordinator_edit_globs")
            if isinstance(globs, list):
                for req_glob in _REQUIRED_COORDINATOR_EDIT_GLOBS:
                    if req_glob not in globs:
                        globs.append(req_glob)
                        changes.append(f"added:topology.allowed_coordinator_edit_globs:{req_glob}")
                        mutated = True

    return mutated

_REV32_BY_LEVEL_DEFAULTS: dict[str, dict[str, int]] = {
    "L0": {"yellow_turns": 50, "red_turns": 60},
    "L1": {"yellow_turns": 15, "red_turns": 20},
    "L2": {"yellow_turns": 15, "red_turns": 20},
    "L3": {"yellow_turns": 15, "red_turns": 20},
}

_LEGACY_L0_TURNS: dict[str, tuple[int, int]] = {
    "yellow_turns": (300, 50),
    "red_turns": (450, 60),
}

# Flat v1.0 legacy keys mapped into nested sections by `config_loader._normalize_legacy_keys()`.
_LEGACY_FLAT_KEY_MAP: dict[str, str] = {
    "default_l0_model": "models.l0",
    "default_l1_model": "models.l1",
    "default_l2_model": "models.l2",
    "default_worker_model": "models.worker",
    "default_subagent_model": "models.subagent",
    "default_peer_sniper_model": "models.peer_sniper",
    "shift_thresholds": "shift_budgets",
    "worktree_root": "paths.worktree_root",
    "ops_runtime_dir": "paths.ops_runtime_dir",
    "current_state_path": "paths.current_state_path",
    "shifts_dir": "paths.shifts_dir",
    "default_interactive_level": "interactive_defaults.level",
    "default_interactive_role": "interactive_defaults.role",
    "github_board": "github",
    "github_repo": "github.repo",
    "github_area_labels": "github.area_labels",
    "peer_swarms": "github.peer_swarms",
    "forbidden_path_patterns": "safety_rails.forbidden_path_patterns",
}

_VERSION_NUM_RE = re.compile(r"\d+")
_V1_AGENTS_HEADER_RE = re.compile(
    r"^(?P<title># [^\n]+ — Project Cartridge \(`AGENTS\.md`\)\n\n)"
    r"> \*\*Layer 1 Org OS:\*\* Powered by \*\*Fractalpus\*\* \(`fractalpus\.config\.json` \+ `\.ops/fractalpus\.json`\)\.\n"
    r"> \*\*Live State:\*\* Read `\.ops/CURRENT\.md` and `\.ops/MISSION\.json` at session start before editing or dispatching work\.\n\n"
    r"## 1\. Model Tiers & Org Routing\n"
    r"Model tiers and banned models are configured in \*\*one place\*\*: `\.ops/fractalpus\.json` \(overriding the plugin default `fractalpus\.config\.json`\)\.\n"
    r"Update tiers in one command:\n"
    r"```bash\n"
    r"fractalpus models set --l0 <model> --l1 <model> --l2 <model> --worker <model>\n"
    r"```\n"
    r"- \*\*L0 \(`[^`\n]*`\):\*\* Portfolio strategy, ground-truth checks, and cross-shift coordination\.\n"
    r"- \*\*L1 \(`[^`\n]*`\):\*\* Domain lead owning a coherent workstream and dispatching (?:L2/worker lanes|L2 -> Mode A L3 -> worker lanes)\.\n"
    r"- \*\*L2 \(`[^`\n]*`\):\*\* Feature coordinator (?:/ reviewer driving scoped branches to merged PRs|driving scoped branches via Mode A L3 -> atomic workers)\.\n"
    r"- \*\*Workers \(`[^`\n]*`\):\*\* Disjoint (?:file authors, investigators, and verifiers|leaf authors, investigators, and verifiers \(under L3\))\.\n\n"
    r"## 2\. Core Engineering Laws\n"
    r"- \*\*Honesty Ladder:\*\* Never conflate \*Intended\*, \*Implemented\*, \*Tested\*, \*Merged\*, and \*Verified Live\*\. Attach command receipts to every claim\.\n"
    r"- \*\*Small Real PRs:\*\* Land changes on feature branches -> open PR -> independent review -> merge -> fast-forward `main`\. Never force-push or bypass hooks\.\n"
    r"- \*\*Disjoint Ownership:\*\* One writer per file\. Parallel workers share a workspace only on strictly disjoint file sets\.\n"
    r"- \*\*Zero Secrets:\*\* Never commit API keys, tokens, private credentials, or machine-local usernames/paths\.\n"
    r"(?:- \*\*Ghost Hands \(Default-ON, `ghost_hands\.enabled: true`\):\*\* Tier A runs autonomous hyper-parallel real-browser and native desktop automation in isolated virtual desktops/tab groups; Tier B auto-pauses per-tab/action for explicit human confirmation on payments, external posts/messages, destructive mutations, or login/MFA/CAPTCHA walls\.\n)?"
    r"(?:- \*\*Hard Privacy Rail:\*\* Real desktop/browser captures stay strictly private/local outside git \(`\.ops/`, `\.ops/captures/`, `\*\.cul-capture\.png`, `\*\.cul-capture\.mp4` excluded via `\.gitignore`\); never commit real PC screenshots/video or post them externally\.\n)?"
    r"(?:- \*\*Hosted-Jev Honesty:\*\* Jev Vision and System-1 triage invoke the hosted `jev-1\.16\.0` API with verifiable receipts \(never claim local-only or zero-cost Jev execution\)\.\n)?"
    r"\n"
    r"(?=## 3\. Project-Specific Rules(?:\n|$))"
)


def _atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text atomically using a sibling temp file + `os.replace()`."""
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
    """Write a JSON object atomically with deterministic formatting."""
    _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read a JSON object from `path`, returning `(data, error)`."""
    if not path.is_file():
        return None, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return None, f"invalid JSON in {path}: {exc}"
    if not isinstance(raw, dict):
        return None, f"expected JSON object in {path}, got {type(raw).__name__}"
    return raw, None


def _load_plugin_defaults(plugin_root: Path) -> dict[str, Any]:
    """Load canonical plugin defaults from `plugin_root/fractalpus.config.json`."""
    raw, _err = _read_json_dict(plugin_root / "fractalpus.config.json")
    if raw:
        return config_loader._normalize_legacy_keys(raw)
    return copy.deepcopy(config_loader._FALLBACK_DEFAULTS)


def _target_schema_version(defaults: dict[str, Any]) -> str:
    """Return the active target schema version aligned with plugin defaults."""
    val = defaults.get("schema_version")
    if isinstance(val, str) and val.strip():
        return val.strip()
    return CURRENT_SCHEMA_VERSION


def _parse_version_tuple(raw: Any) -> tuple[int, ...] | None:
    """Parse a numeric schema version like `'1.0'` or `'1.2.3'` into an int tuple."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    parts = [int(p) for p in _VERSION_NUM_RE.findall(text)]
    if not parts:
        return None
    while len(parts) < 2:
        parts.append(0)
    return tuple(parts)


def _normalize_legacy_config(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Normalize flat legacy `ORG_CONFIG.json` keys into nested canonical Fractalpus schema."""
    normalized = config_loader._normalize_legacy_keys(raw)
    changes: list[str] = []
    for old_key, target_path in _LEGACY_FLAT_KEY_MAP.items():
        if old_key in normalized:
            normalized.pop(old_key, None)
            changes.append(f"migrated_legacy_key:{old_key}->{target_path}")
    return normalized, changes


def _additive_deep_merge(
    target: dict[str, Any],
    source: dict[str, Any],
    *,
    prefix: str = "",
    tag: str = "added",
) -> tuple[dict[str, Any], list[str]]:
    """Recursively add ONLY missing keys from `source` into `target` without overwriting values."""
    out = copy.deepcopy(target)
    changes: list[str] = []
    for key, src_val in source.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if key not in out:
            out[key] = copy.deepcopy(src_val)
            changes.append(f"{tag}:{dotted}")
        elif isinstance(src_val, dict) and isinstance(out[key], dict):
            merged_sub, sub_changes = _additive_deep_merge(
                out[key], src_val, prefix=dotted, tag=tag
            )
            out[key] = merged_sub
            changes.extend(sub_changes)
    return out, changes


def _choose_archive_path(ops_dir: Path) -> Path:
    """Return a non-clobbering archive path for migrated `ORG_CONFIG.json`."""
    primary = ops_dir / LEGACY_ARCHIVE_NAME
    if not primary.exists():
        return primary
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = ops_dir / f"{LEGACY_CONFIG_NAME}.migrated.{stamp}.bak"
    counter = 1
    while candidate.exists():
        candidate = ops_dir / f"{LEGACY_CONFIG_NAME}.migrated.{stamp}.{counter}.bak"
        counter += 1
    return candidate


def _extract_backfill_defaults(defaults: dict[str, Any]) -> dict[str, Any]:
    """Select canonical top-level sections from plugin defaults for repo backfill."""
    return {
        key: copy.deepcopy(defaults[key])
        for key in CANONICAL_CONFIG_SECTIONS
        if key in defaults
    }


def _migrate_repo_config_impl(
    repo_dir: Path,
    plugin_root: Path,
    dry_run: bool = False,
    migrate_legacy: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Internal config migrator returning `(report, effective_config)`."""
    ops_dir = repo_dir / ".ops"
    modern_path = ops_dir / MODERN_CONFIG_NAME
    legacy_path = ops_dir / LEGACY_CONFIG_NAME

    defaults = _load_plugin_defaults(plugin_root)
    target_version = _target_schema_version(defaults)
    backfill_defaults = _extract_backfill_defaults(defaults)

    modern_exists = modern_path.is_file()
    legacy_exists = legacy_path.is_file()

    report: dict[str, Any] = {
        "status": "unchanged",
        "changed": False,
        "dry_run": bool(dry_run),
        "config_path": str(modern_path),
        "legacy_config_path": str(legacy_path) if legacy_exists else None,
        "legacy_archived_to": None,
        "legacy_preserved": bool(legacy_exists),
        "schema_version_before": None,
        "schema_version_after": None,
        "changes": [],
        "warnings": [],
    }

    if not modern_exists and not legacy_exists:
        report["status"] = "skipped"
        report["warnings"].append(
            "no .ops/fractalpus.json or .ops/ORG_CONFIG.json found (run `fractalpus init` for new repos)"
        )
        return report, copy.deepcopy(defaults)

    changes: list[str] = []
    warnings: list[str] = []
    working: dict[str, Any] = {}
    config_needs_write = False
    should_archive_legacy = False

    if modern_exists:
        modern_raw, modern_err = _read_json_dict(modern_path)
        if modern_err or modern_raw is None:
            report["status"] = "error"
            report["warnings"].append(modern_err or f"failed reading {modern_path}")
            return report, copy.deepcopy(defaults)
        working = copy.deepcopy(modern_raw)
        report["schema_version_before"] = (
            str(working.get("schema_version")).strip()
            if working.get("schema_version") is not None
            else None
        )

        if legacy_exists:
            if migrate_legacy:
                legacy_raw, legacy_err = _read_json_dict(legacy_path)
                if legacy_err or legacy_raw is None:
                    report["status"] = "error"
                    report["warnings"].append(legacy_err or f"failed reading {legacy_path}")
                    return report, config_loader._deep_merge(defaults, working)
                legacy_norm, legacy_map_changes = _normalize_legacy_config(legacy_raw)
                # Preserve existing fractalpus.json values; only add missing keys from legacy.
                working, legacy_add_changes = _additive_deep_merge(
                    working, legacy_norm, tag="merged_legacy"
                )
                if legacy_add_changes:
                    changes.extend(legacy_map_changes)
                    changes.extend(legacy_add_changes)
                    config_needs_write = True
                should_archive_legacy = True
            else:
                warnings.append(
                    f"legacy {LEGACY_CONFIG_NAME} still present alongside {MODERN_CONFIG_NAME}; "
                    "re-run with --migrate-legacy to merge missing keys and archive it"
                )
    else:
        # Only legacy ORG_CONFIG.json exists: create .ops/fractalpus.json non-destructively.
        legacy_raw, legacy_err = _read_json_dict(legacy_path)
        if legacy_err or legacy_raw is None:
            report["status"] = "error"
            report["warnings"].append(legacy_err or f"failed reading {legacy_path}")
            return report, copy.deepcopy(defaults)
        report["schema_version_before"] = (
            str(legacy_raw.get("schema_version")).strip()
            if legacy_raw.get("schema_version") is not None
            else None
        )
        legacy_norm, legacy_map_changes = _normalize_legacy_config(legacy_raw)
        working = legacy_norm
        changes.append(f"created:{MODERN_CONFIG_NAME}")
        changes.extend(legacy_map_changes)
        config_needs_write = True
        if migrate_legacy:
            should_archive_legacy = True

    # Ensure schema_version is present / upgraded without downgrading newer versions.
    raw_ver_before = working.get("schema_version")
    ver_before_str = str(raw_ver_before).strip() if raw_ver_before is not None else ""
    parsed_before = _parse_version_tuple(ver_before_str)
    parsed_target = _parse_version_tuple(target_version)

    if not ver_before_str:
        working["schema_version"] = target_version
        changes.append(f"added:schema_version={target_version}")
        config_needs_write = True
    elif ver_before_str != target_version:
        if parsed_before is not None and parsed_target is not None and parsed_before > parsed_target:
            warnings.append(
                f"repo schema_version {ver_before_str!r} is newer than plugin {target_version!r}; "
                "leaving schema_version unchanged"
            )
        else:
            working["schema_version"] = target_version
            changes.append(f"updated:schema_version:{ver_before_str}->{target_version}")
            config_needs_write = True

    # Additive-only backfill of missing sections/keys from plugin defaults.
    working, backfill_changes = _additive_deep_merge(working, backfill_defaults, tag="added")
    if backfill_changes:
        changes.extend(backfill_changes)
        config_needs_write = True

    # Ensure Automatic Transmission sections/keys exist without clobbering user overrides.
    auto_tx_defaults: dict[str, Any] = {
        "adaptive_routing": defaults.get("adaptive_routing", _DEFAULT_ADAPTIVE_ROUTING),
        "gear_state": defaults.get("gear_state", _DEFAULT_GEAR_STATE),
        "jev": defaults.get("jev", _DEFAULT_JEV),
        "gears": defaults.get("gears", _DEFAULT_GEARS),
        "models": {"role_overrides": {}},
    }
    working, auto_tx_changes = _additive_deep_merge(working, auto_tx_defaults, tag="added")
    if auto_tx_changes:
        changes.extend(auto_tx_changes)
        config_needs_write = True

    # Replace untouched legacy gear fanout_cap defaults with None (preserve custom numeric caps).
    gears_obj = working.get("gears")
    if isinstance(gears_obj, dict):
        for gear_name, legacy_cap in _LEGACY_FANOUT_CAPS.items():
            gear_cfg = gears_obj.get(gear_name)
            if isinstance(gear_cfg, dict) and gear_cfg.get("fanout_cap") == legacy_cap:
                gear_cfg["fanout_cap"] = None
                changes.append(f"updated:gears.{gear_name}.fanout_cap:{legacy_cap}->null")
                config_needs_write = True

    # Apply Rev 40 QualityMaxx model tier & gear upgrades (replace untouched prior shipped
    # defaults only; preserve any explicit user custom overrides).
    models_obj = working.get("models")
    if isinstance(models_obj, dict):
        for tier_key, (old_slug, new_slug) in _REV40_LEGACY_MODEL_UPGRADES.items():
            if models_obj.get(tier_key) == old_slug:
                models_obj[tier_key] = new_slug
                changes.append(f"updated:models.{tier_key}:{old_slug}->{new_slug}")
                config_needs_write = True
        allowed_l0 = models_obj.get("allowed_l0_models")
        if (
            isinstance(allowed_l0, list)
            and models_obj.get("l0") == "gemini-4-neon-xhigh"
            and "gemini-4-neon-xhigh" not in allowed_l0
        ):
            allowed_l0.append("gemini-4-neon-xhigh")
            changes.append("updated:models.allowed_l0_models:+gemini-4-neon-xhigh")
            config_needs_write = True
        if models_obj.get("allowed_peer_sniper_models") == _REV40_LEGACY_ALLOWED_PEER_SNIPER_MODELS:
            models_obj["allowed_peer_sniper_models"] = list(_REV40_ALLOWED_PEER_SNIPER_MODELS)
            changes.append("updated:models.allowed_peer_sniper_models:rev40_qualitymaxx")
            config_needs_write = True

    if isinstance(gears_obj, dict):
        for gear_name, tier_upgrades in _REV40_LEGACY_GEAR_MODEL_UPGRADES.items():
            gear_cfg = gears_obj.get(gear_name)
            if not isinstance(gear_cfg, dict):
                continue
            gear_models = gear_cfg.get("models")
            if isinstance(gear_models, dict):
                for tier_key, (old_list, new_list) in tier_upgrades.items():
                    if gear_models.get(tier_key) == old_list:
                        gear_models[tier_key] = list(new_list)
                        changes.append(
                            f"updated:gears.{gear_name}.models.{tier_key}:{old_list}->{new_list}"
                        )
                        config_needs_write = True
            range_pair = _REV40_LEGACY_GEAR_INTELLIGENCE_RANGES.get(gear_name)
            if range_pair is not None:
                old_range, new_range = range_pair
                if gear_cfg.get("intelligence_range") == old_range:
                    gear_cfg["intelligence_range"] = list(new_range)
                    changes.append(
                        f"updated:gears.{gear_name}.intelligence_range:{old_range}->{new_range}"
                    )
                    config_needs_write = True

    # Apply 75%/85% Context-First shift_budgets migration while preserving custom overrides.
    if _apply_shift_budget_75_85_migration(working, changes):
        config_needs_write = True

    # Double-check against original modern file text for exact idempotency.
    if modern_exists and config_needs_write:
        orig_raw, _ = _read_json_dict(modern_path)
        if orig_raw == working:
            config_needs_write = False
            changes = [c for c in changes if not c.startswith(("added:", "updated:", "merged_legacy:"))]

    archive_path: Path | None = None
    if should_archive_legacy and legacy_exists:
        archive_path = _choose_archive_path(ops_dir)
        changes.append(f"archived:{LEGACY_CONFIG_NAME}->{archive_path.name}")

    any_changed = bool(config_needs_write or (should_archive_legacy and legacy_exists))

    if any_changed and not dry_run:
        if config_needs_write:
            _atomic_write_json(modern_path, working)
        if should_archive_legacy and legacy_exists and archive_path is not None:
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy_path), str(archive_path))

    report["changed"] = any_changed
    report["changes"] = changes
    report["warnings"] = warnings
    report["schema_version_after"] = (
        str(working.get("schema_version")).strip()
        if working.get("schema_version") is not None
        else None
    )
    if archive_path is not None:
        report["legacy_archived_to"] = str(archive_path)
        report["legacy_preserved"] = False if not dry_run else True
    else:
        report["legacy_preserved"] = bool(legacy_exists)

    if not any_changed:
        report["status"] = "unchanged"
    elif not modern_exists:
        report["status"] = "migrated"
    else:
        report["status"] = "updated"

    effective_cfg = config_loader._deep_merge(defaults, config_loader._normalize_legacy_keys(working))
    return report, effective_cfg


def migrate_repo_config(
    repo_dir: str | Path,
    plugin_root: str | Path,
    dry_run: bool = False,
    migrate_legacy: bool = False,
) -> dict[str, Any]:
    """Run idempotent, non-destructive `.ops/` schema migration on `repo_dir`.

    Never overwrites existing custom values in `.ops/fractalpus.json`.
    When `.ops/ORG_CONFIG.json` exists without `.ops/fractalpus.json`, normalizes
    flat legacy keys into the canonical nested schema. Keeps `.ops/ORG_CONFIG.json`
    intact unless `migrate_legacy=True`, in which case it is archived to
    `.ops/ORG_CONFIG.json.migrated.bak` (skipped when `dry_run=True`).
    """
    report, _effective = _migrate_repo_config_impl(
        repo_dir=Path(repo_dir).expanduser().resolve(),
        plugin_root=Path(plugin_root).expanduser().resolve(),
        dry_run=dry_run,
        migrate_legacy=migrate_legacy,
    )
    return report


def _format_concurrency_cap(key: str, raw: Any) -> str:
    """Format a concurrency cap key for the managed AGENTS.md block."""
    if raw is None or isinstance(raw, bool):
        return f"`{key}=unlimited` (`null`)"
    if isinstance(raw, str):
        stripped = raw.strip().lower()
        if stripped in ("", "unlimited", "null", "none"):
            return f"`{key}=unlimited` (`null`)"
    try:
        parsed = int(raw)
    except (TypeError, ValueError):
        return f"`{key}=unlimited` (`null`)"
    if parsed <= 0:
        return f"`{key}=unlimited` (`null`)"
    return f"`{key}={parsed}`"


def render_managed_agents_block(
    cfg: dict[str, Any],
    plugin_root: str | Path | None = None,
) -> str:
    """Render the managed Fractalpus `AGENTS.md` section wrapped in sentinel markers."""
    loaded = cfg
    if plugin_root is not None:
        defaults = _load_plugin_defaults(Path(plugin_root).expanduser().resolve())
        loaded = config_loader._deep_merge(defaults, config_loader._normalize_legacy_keys(cfg))
    else:
        loaded = config_loader._deep_merge(
            config_loader._FALLBACK_DEFAULTS,
            config_loader._normalize_legacy_keys(cfg),
        )

    org_name = str(loaded.get("org_name") or "Fractalpus").strip() or "Fractalpus"
    model_l0 = config_loader.resolve_model("l0", cfg=loaded)
    model_l1 = config_loader.resolve_model("l1", cfg=loaded)
    model_l2 = config_loader.resolve_model("l2", cfg=loaded)
    model_worker = config_loader.resolve_model("worker", cfg=loaded)
    topo = config_loader.resolve_topology(cfg=loaded)
    planning_cfg = loaded.get("planning") if isinstance(loaded.get("planning"), dict) else {}
    caps_summary = ", ".join([
        _format_concurrency_cap("topology.max_parallel_l1", topo.get("max_parallel_l1")),
        _format_concurrency_cap("topology.max_parallel_l2_per_l1", topo.get("max_parallel_l2_per_l1")),
        _format_concurrency_cap("topology.max_parallel_l3_per_l2", topo.get("max_parallel_l3_per_l2")),
        _format_concurrency_cap("topology.max_subagents_per_l3", topo.get("max_subagents_per_l3")),
        _format_concurrency_cap("topology.max_workers_per_l2", topo.get("max_workers_per_l2")),
        _format_concurrency_cap("planning.default_max_l2_per_l1", planning_cfg.get("default_max_l2_per_l1")),
    ])
    gh_hands = loaded.get("ghost_hands") if isinstance(loaded.get("ghost_hands"), dict) else {}
    if gh_hands.get("enabled") is False:
        ghost_hands_line = (
            "- **Ghost Hands (Disabled, `ghost_hands.enabled: false`):** "
            "Tier A autonomous hyper-parallel real-browser and native desktop automation is "
            "disabled; Tier B still auto-pauses per-tab/action for explicit human confirmation "
            "on payments, external posts/messages, destructive mutations, or login/MFA/CAPTCHA walls."
        )
    else:
        ghost_hands_line = (
            "- **Ghost Hands (Default-ON, `ghost_hands.enabled: true`):** "
            "Tier A runs autonomous hyper-parallel real-browser and native desktop automation "
            "in isolated virtual desktops/tab groups; Tier B auto-pauses per-tab/action for "
            "explicit human confirmation on payments, external posts/messages, destructive "
            "mutations, or login/MFA/CAPTCHA walls."
        )
    bm = loaded.get("banned_models") if isinstance(loaded.get("banned_models"), dict) else {}
    univ_banned = ", ".join(str(x) for x in (bm.get("universal_substrings") or []) if str(x).strip()) or "none"
    gh_repo = config_loader.resolve_github_repo(cfg=loaded)

    lines = [
        AGENTS_MANAGED_START,
        f"> **Layer 1 Org OS:** Powered by **{org_name}** (`fractalpus.config.json` + `.ops/fractalpus.json`).",
        "> **Live State:** Read `.ops/CURRENT.md` and `.ops/MISSION.json` at session start before editing or dispatching work.",
        "",
        "### Model Tiers & Org Routing",
        "Model tiers and banned models are configured in **one place**: `.ops/fractalpus.json` (overriding the plugin default `fractalpus.config.json`).",
        "Update tiers in one command:",
        "```bash",
        "fractalpus models set --l0 <model> --l1 <model> --l2 <model> --worker <model>",
        "```",
        f"- **L0 (`{model_l0}`):** Portfolio strategy, ground-truth checks, and cross-shift coordination.",
        f"- **L1 (`{model_l1}`):** Domain lead owning a coherent workstream and dispatching L2 -> Mode A L3 -> worker lanes.",
        f"- **L2 (`{model_l2}`):** Feature coordinator driving scoped branches via Mode A L3 -> atomic workers.",
        f"- **Workers (`{model_worker}`):** Disjoint leaf authors, investigators, and verifiers (under L3).",
        f"- **Banned (universal):** `{univ_banned}`",
        (
            f"- **Topology Caps (`#unlimited` default):** {caps_summary}. "
            "Unbounded `#unlimited` effective parallelism—bounded *only* by strict disjoint file "
            "ownership and real task coupling—is Fractalpus's core superpower; arbitrary slot caps "
            "are anti-patterns that throttle throughput for no safety gain. (Users may still opt into "
            "custom numeric caps during onboarding for strict API/hardware budgets, though `unlimited` "
            "is extremely highly recommended.)"
        ),
        "- **Adaptive Topology:** Strict 4-tier (`L0 -> L1 -> L2 -> Mode A L3 -> atomic /swarm workers & subagents`) for multi-subsystem waves; 1-hop sniper fast path (`fractalpus bus launch-sniper`) for focused fixes.",
        "- **Living Organism CLI:** `fractalpus status` · `fractalpus doctor` · `fractalpus capabilities --verify-live` · `fractalpus rsi`",
    ]
    if gh_repo:
        lines.append(f"- **GitHub Board:** `{gh_repo}`")
    lines.extend([
        "",
        "### Core Engineering Laws",
        "- **Honesty Ladder:** Never conflate *Intended*, *Implemented*, *Tested*, *Merged*, and *Verified Live*. Attach command receipts to every claim.",
        "- **Small Real PRs:** Land changes on feature branches -> open PR -> independent review -> merge -> fast-forward `main`. Never force-push or bypass hooks.",
        "- **Disjoint Ownership:** One writer per file. Parallel workers share a workspace only on strictly disjoint file sets.",
        "- **Zero Secrets:** Never commit API keys, tokens, private credentials, or machine-local usernames/paths.",
        ghost_hands_line,
        "- **Hard Privacy Rail:** Real desktop/browser captures stay strictly private/local outside git (`.ops/`, `.ops/captures/`, `*.cul-capture.png`, `*.cul-capture.mp4` excluded via `.gitignore`); never commit real PC screenshots/video or post them externally.",
        "- **Hosted-Jev Honesty:** Jev Vision and System-1 triage invoke the hosted `jev-1.16.0` API with verifiable receipts (never claim local-only or zero-cost Jev execution).",
        AGENTS_MANAGED_END,
    ])
    return "\n".join(lines)


def migrate_agents_md(
    repo_dir: str | Path,
    plugin_root: str | Path,
    cfg: dict[str, Any],
    dry_run: bool = False,
) -> dict[str, Any]:
    """Safely upgrade the managed Fractalpus block in `repo_dir/AGENTS.md`.

    Cases:
      - Missing `AGENTS.md`: skip cleanly without error or file creation.
      - Markers already present: replace ONLY the managed block (inclusive),
        preserving 100% of surrounding custom content. Zero writes if unchanged.
      - Markers absent: if the file matches the exact unmodified v1.0 `fractalpus init`
        header, replace only that boilerplate span while keeping the title and
        everything from `## 3. Project-Specific Rules` onward verbatim; otherwise
        prepend the managed block above the entire existing file verbatim.
    """
    repo_path = Path(repo_dir).expanduser().resolve()
    plugin_path = Path(plugin_root).expanduser().resolve()
    agents_path = repo_path / "AGENTS.md"

    report: dict[str, Any] = {
        "status": "skipped",
        "mode": "missing",
        "changed": False,
        "dry_run": bool(dry_run),
        "path": str(agents_path),
        "reason": "",
        "warnings": [],
    }

    if not agents_path.is_file():
        report["reason"] = "skipped (no AGENTS.md)"
        return report

    try:
        raw_text = agents_path.read_text(encoding="utf-8-sig")
    except Exception as exc:
        report["status"] = "error"
        report["mode"] = "read_error"
        report["reason"] = f"failed reading AGENTS.md: {exc}"
        report["warnings"].append(report["reason"])
        return report

    normalized_existing = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    managed_block = render_managed_agents_block(cfg, plugin_root=plugin_path)

    start_count = normalized_existing.count(AGENTS_MANAGED_START)
    end_count = normalized_existing.count(AGENTS_MANAGED_END)

    if start_count > 0 or end_count > 0:
        if start_count != 1 or end_count != 1:
            msg = (
                f"malformed managed markers in AGENTS.md "
                f"(start={start_count}, end={end_count}); leaving file untouched"
            )
            report["status"] = "error"
            report["mode"] = "malformed_markers"
            report["reason"] = msg
            report["warnings"].append(msg)
            return report
        start_idx = normalized_existing.index(AGENTS_MANAGED_START)
        end_idx = normalized_existing.index(AGENTS_MANAGED_END)
        if end_idx < start_idx:
            msg = "malformed managed markers in AGENTS.md (END appears before START); leaving file untouched"
            report["status"] = "error"
            report["mode"] = "malformed_markers"
            report["reason"] = msg
            report["warnings"].append(msg)
            return report

        end_after = end_idx + len(AGENTS_MANAGED_END)
        updated_text = (
            normalized_existing[:start_idx]
            + managed_block
            + normalized_existing[end_after:]
        )
        report["mode"] = "markers_present"
        if updated_text == normalized_existing:
            report["status"] = "unchanged"
            report["changed"] = False
            report["reason"] = "managed block already up to date"
            return report
        if not dry_run:
            _atomic_write_text(agents_path, updated_text)
        report["status"] = "updated"
        report["changed"] = True
        report["reason"] = "updated managed block between markers"
        return report

    # Case C: No managed markers present yet.
    if not normalized_existing.strip():
        updated_text = managed_block + "\n"
        report["mode"] = "prepended_empty"
    else:
        v1_match = _V1_AGENTS_HEADER_RE.match(normalized_existing)
        if v1_match is not None:
            title_part = v1_match.group("title")
            tail = normalized_existing[v1_match.end() :]
            updated_text = f"{title_part}{managed_block}\n\n{tail}"
            report["mode"] = "wrapped_v1_header"
        else:
            updated_text = f"{managed_block}\n\n{normalized_existing}"
            report["mode"] = "prepended_existing"

    if not dry_run:
        _atomic_write_text(agents_path, updated_text)
    report["status"] = "updated"
    report["changed"] = True
    report["reason"] = (
        "wrapped v1.0 Fractalpus header in managed markers (preserved project rules)"
        if report["mode"] == "wrapped_v1_header"
        else "prepended managed block above existing AGENTS.md verbatim"
    )
    return report


def _detect_path_kind(path: Path) -> str:
    """Classify a filesystem entry as `'junction'`, `'symlink'`, or `'directory'`."""
    # Check junction first on Windows (Python 3.12+ exposes os.path.isjunction).
    is_junc_fn = getattr(os.path, "isjunction", None)
    if callable(is_junc_fn):
        try:
            if is_junc_fn(path):
                return "junction"
        except OSError:
            pass
    if os.name == "nt":
        try:
            st = os.lstat(path)
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
            if getattr(st, "st_file_attributes", 0) & reparse_flag:
                if not path.is_symlink():
                    return "junction"
        except OSError:
            pass
    try:
        if path.is_symlink():
            return "symlink"
    except OSError:
        pass
    return "directory"


def _resolve_link_target(path: Path, kind: str) -> str | None:
    """Best-effort target resolution for junctions/symlinks."""
    if kind not in ("junction", "symlink"):
        return None
    try:
        return str(os.readlink(path))
    except OSError:
        try:
            return str(path.resolve())
        except OSError:
            return None


def _build_cutover_steps(path: Path, name: str, kind: str, target: str | None) -> list[str]:
    """Generate concrete, safe, cross-OS manual removal/cutover instructions."""
    p_str = str(path)
    steps: list[str] = []
    if kind == "junction":
        target_note = f" (points to {target})" if target else ""
        steps.append(f"Verify `{name}` is a Windows NTFS junction{target_note} before removing.")
        steps.append(f'Remove only the junction link on Windows CMD: rmdir "{p_str}"')
        steps.append(f'Or on PowerShell: (Get-Item -LiteralPath "{p_str}").Delete()')
        steps.append("Do NOT delete the junction target directory if you want to keep a backup.")
    elif kind == "symlink":
        target_note = f" (points to {target})" if target else ""
        steps.append(f"Verify `{name}` is a symlink{target_note} before unlinking.")
        steps.append(f'On macOS/Linux: rm "{p_str}"')
        steps.append(f'On Windows CMD: rmdir "{p_str}"')
    else:
        backup_dir = path.parent.parent / f"{path.parent.name}.backup"
        steps.append(f"Confirm `{p_str}` has no uncommitted changes or custom rules you need to keep.")
        steps.append(f"Optional backup: move `{p_str}` to `{backup_dir / name}` before deleting.")
        steps.append(f'On macOS/Linux: rm -rf "{p_str}"')
        steps.append(f'On Windows PowerShell: Remove-Item -LiteralPath "{p_str}" -Recurse -Force')
    steps.append("Run `fractalpus doctor` and restart your agent session so only Fractalpus loads.")
    return steps


def detect_legacy_plugins(plugins_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Scan `plugins_dir` (default `~/.gemini/config/plugins`) for legacy/conflicting plugins.

    Never modifies or deletes any directory automatically. Returns structured entries with
    `name`, `path`, `kind` (`junction`|`symlink`|`directory`), `target`, `reason`, and
    cross-OS `cutover_steps`.
    """
    base_dir = (
        Path(plugins_dir).expanduser()
        if plugins_dir is not None
        else (Path.home() / ".gemini" / "config" / "plugins")
    )
    if not base_dir.is_dir():
        return []

    findings: list[dict[str, Any]] = []
    try:
        entries = sorted(base_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []

    for entry in entries:
        name = entry.name.lower()
        if name == "fractalpus":
            continue

        kind = _detect_path_kind(entry)
        try:
            is_dir_like = kind in ("junction", "symlink") or entry.is_dir()
        except OSError:
            is_dir_like = False

        is_dot_or_staging_shadow = (
            name.startswith("..fractalpus")
            or name.startswith(".fractalpus")
            or "staging" in name
        )
        if not is_dir_like and not is_dot_or_staging_shadow:
            continue

        reasons: list[str] = []
        detected_name = entry.name
        shadow_conflict = False

        if is_dot_or_staging_shadow:
            shadow_conflict = True
            reasons.append(
                f"shadow/staging entry {entry.name!r} inside plugins_dir alphabetically shadows Fractalpus"
            )

        if entry.name.lower() in LEGACY_PLUGIN_NAMES:
            reasons.append(
                f"legacy plugin directory name {entry.name!r} conflicts with Fractalpus"
            )

        pj_path = entry / "plugin.json"
        if is_dir_like and pj_path.is_file():
            pj_data, _pj_err = _read_json_dict(pj_path)
            if pj_data:
                pj_name_raw = str(pj_data.get("name") or "").strip()
                pj_name = pj_name_raw.lower()
                if pj_name_raw:
                    detected_name = pj_name_raw
                if pj_name in CONFLICTING_PLUGIN_NAMES:
                    if pj_name == "fractalpus":
                        shadow_conflict = True
                    reasons.append(
                        f"plugin.json declares conflicting name {pj_name_raw!r}"
                    )
                else:
                    try:
                        serialized = json.dumps(pj_data).lower()
                    except Exception:
                        serialized = ""
                    if "megaultraswarm" in serialized:
                        reasons.append("plugin.json references legacy 'megaultraswarm'")

        if not reasons:
            continue

        target = _resolve_link_target(entry, kind)
        item_dict: dict[str, Any] = {
            "name": detected_name,
            "path": str(entry),
            "kind": kind,
            "target": target,
            "reason": "; ".join(reasons),
            "cutover_steps": _build_cutover_steps(entry, detected_name, kind, target),
        }
        if shadow_conflict:
            item_dict["shadow_conflict"] = True
        findings.append(item_dict)

    return findings


def migrate_user_global_config(
    user_config_path: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently migrate ``~/.config/fractalpus/config.json`` legacy shift_budgets.

    Preserves all custom user overrides outside known legacy defaults.
    """
    cfg_path = (
        Path(user_config_path).expanduser()
        if user_config_path is not None
        else Path.home() / ".config" / "fractalpus" / "config.json"
    )
    report: dict[str, Any] = {
        "path": str(cfg_path),
        "exists": cfg_path.is_file(),
        "changed": False,
        "changes": [],
        "status": "absent",
    }
    if not cfg_path.is_file():
        return report
    raw, err = _read_json_dict(cfg_path)
    if err is not None or not isinstance(raw, dict):
        report["status"] = "skipped_invalid_json"
        return report
    working = copy.deepcopy(raw)
    changes: list[str] = []
    mutated = _apply_shift_budget_75_85_migration(working, changes)
    if mutated and working != raw:
        if not dry_run:
            _atomic_write_json(cfg_path, working)
        report["changed"] = True
        report["changes"] = changes
        report["status"] = "updated"
    else:
        report["status"] = "unchanged"
    return report


def run_repo_upgrade(
    repo_dir: str | Path,
    plugin_root: str | Path | None = None,
    dry_run: bool = False,
    migrate_legacy: bool = False,
    plugins_dir: str | Path | None = None,
    migrate_user_config: bool = True,
) -> dict[str, Any]:
    """Orchestrate full idempotent upgrade for a repository and report legacy plugin conflicts.

    Returns a JSON-serializable report dict with keys:
      `repo_dir`, `dry_run`, `changed`, `config`, `user_config`, `agents_md`,
      `legacy_plugins`, `actions`, `warnings`.
    """
    repo_path = Path(repo_dir).expanduser().resolve()
    plugin_path = (
        Path(plugin_root).expanduser().resolve()
        if plugin_root is not None
        else config_loader.resolve_plugin_root()
    )

    cfg_report, effective_cfg = _migrate_repo_config_impl(
        repo_dir=repo_path,
        plugin_root=plugin_path,
        dry_run=dry_run,
        migrate_legacy=migrate_legacy,
    )
    user_cfg_report = (
        migrate_user_global_config(dry_run=dry_run)
        if migrate_user_config
        else {"changed": False, "changes": [], "status": "skipped"}
    )
    agents_report = migrate_agents_md(
        repo_dir=repo_path,
        plugin_root=plugin_path,
        cfg=effective_cfg,
        dry_run=dry_run,
    )
    legacy_plugins = detect_legacy_plugins(plugins_dir=plugins_dir)

    prefix = "[dry-run] " if dry_run else ""
    actions: list[str] = []
    for change in cfg_report.get("changes", []):
        actions.append(f"{prefix}config: {change}")
    for change in user_cfg_report.get("changes", []):
        actions.append(f"{prefix}user_config: {change}")
    if agents_report.get("changed"):
        actions.append(f"{prefix}AGENTS.md: {agents_report.get('reason', 'updated')}")

    warnings: list[str] = []
    warnings.extend(cfg_report.get("warnings", []))
    warnings.extend(agents_report.get("warnings", []))
    if legacy_plugins:
        names = ", ".join(p["name"] for p in legacy_plugins)
        warnings.append(
            f"detected {len(legacy_plugins)} legacy/conflicting plugin(s) ({names}); "
            "review legacy_plugins cutover_steps for manual removal"
        )

    return {
        "repo_dir": str(repo_path),
        "dry_run": bool(dry_run),
        "changed": bool(
            cfg_report.get("changed")
            or user_cfg_report.get("changed")
            or agents_report.get("changed")
        ),
        "config": cfg_report,
        "user_config": user_cfg_report,
        "agents_md": agents_report,
        "legacy_plugins": legacy_plugins,
        "actions": actions,
        "warnings": warnings,
    }


# === Fleet Registry ===

FLEET_REGISTRY_VERSION: int = 1
FLEET_REGISTRY_ENV_VAR: str = "FRACTALPUS_FLEET_REGISTRY"


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _norm_repo_key(p: str | Path) -> str:
    """Return a cross-OS normalized deduplication key for a repository path."""
    return os.path.normcase(os.path.normpath(str(Path(p).expanduser().resolve())))


def resolve_fleet_registry_path(registry_path: str | Path | None = None) -> Path:
    """Resolve the active fleet registry JSON path.

    Precedence: explicit `registry_path` arg > `FRACTALPUS_FLEET_REGISTRY` env var >
    `~/.config/fractalpus/repos.json`.
    """
    if registry_path is not None and str(registry_path).strip():
        return Path(registry_path).expanduser()
    env_val = os.environ.get(FLEET_REGISTRY_ENV_VAR, "").strip()
    if env_val:
        return Path(env_val).expanduser()
    return Path.home() / ".config" / "fractalpus" / "repos.json"


def load_fleet_registry(registry_path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate the fleet registry JSON.

    Returns `{"version": 1, "repos": []}` when the file does not exist yet.
    Raises `ValueError` if an existing registry file is corrupt or has an invalid schema.
    """
    reg_path = resolve_fleet_registry_path(registry_path)
    if not reg_path.exists():
        return {"version": FLEET_REGISTRY_VERSION, "repos": []}
    if not reg_path.is_file():
        raise ValueError(f"fleet registry path is not a file: {reg_path}")
    try:
        raw = json.loads(reg_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise ValueError(f"invalid JSON in fleet registry {reg_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"expected JSON object in fleet registry {reg_path}, got {type(raw).__name__}")
    version = raw.get("version")
    if version is not None and (isinstance(version, bool) or not isinstance(version, int) or version != FLEET_REGISTRY_VERSION):
        raise ValueError(
            f"unsupported fleet registry version {version!r} in {reg_path} (expected {FLEET_REGISTRY_VERSION})"
        )
    repos = raw.get("repos")
    if not isinstance(repos, list):
        raise ValueError(f"expected 'repos' list in fleet registry {reg_path}, got {type(repos).__name__}")
    validated: list[dict[str, Any]] = []
    for idx, entry in enumerate(repos):
        if not isinstance(entry, dict):
            raise ValueError(f"invalid entry at repos[{idx}] in fleet registry {reg_path}: expected object")
        entry_path = entry.get("path")
        if not isinstance(entry_path, str) or not entry_path.strip():
            raise ValueError(f"invalid entry at repos[{idx}] in fleet registry {reg_path}: missing non-empty 'path'")
        validated.append(dict(entry))
    return {"version": FLEET_REGISTRY_VERSION, "repos": validated}


def register_fleet_repo(
    repo_dir: str | Path,
    *,
    name: str | None = None,
    registry_path: str | Path | None = None,
    auto: bool = False,
) -> dict[str, Any]:
    """Add or update a repository entry in the fleet registry atomically.

    When `auto=True`, skips writing to the real default home registry during pytest runs
    (unless `registry_path` or `FRACTALPUS_FLEET_REGISTRY` is explicitly set).
    """
    if (
        auto
        and registry_path is None
        and not os.environ.get(FLEET_REGISTRY_ENV_VAR, "").strip()
        and os.environ.get("PYTEST_CURRENT_TEST")
    ):
        return {"skipped": True, "reason": "pytest_default_registry_guard"}

    reg_path = resolve_fleet_registry_path(registry_path)
    repo_path = Path(repo_dir).expanduser().resolve()
    key = _norm_repo_key(repo_path)

    registry = load_fleet_registry(reg_path)
    now_iso = _utc_now_iso()
    explicit_name = name.strip() if (name is not None and name.strip()) else None

    target_entry: dict[str, Any] | None = None
    action = "added"
    for entry in registry["repos"]:
        if _norm_repo_key(entry["path"]) == key:
            entry["path"] = str(repo_path)
            entry["added_at"] = entry.get("added_at") or now_iso
            entry["last_seen_at"] = now_iso
            if explicit_name is not None:
                entry["name"] = explicit_name
            elif not (isinstance(entry.get("name"), str) and entry["name"].strip()):
                entry["name"] = repo_path.name or str(repo_path)
            target_entry = dict(entry)
            action = "updated"
            break

    if target_entry is None:
        entry_name = explicit_name if explicit_name is not None else (repo_path.name or str(repo_path))
        new_entry: dict[str, Any] = {
            "path": str(repo_path),
            "name": entry_name,
            "added_at": now_iso,
            "last_seen_at": now_iso,
        }
        registry["repos"].append(new_entry)
        target_entry = dict(new_entry)

    _atomic_write_json(reg_path, registry)
    return {
        "action": action,
        "entry": target_entry,
        "registry_path": str(reg_path),
    }


def remove_fleet_repo(
    target: str | Path,
    *,
    registry_path: str | Path | None = None,
) -> dict[str, Any]:
    """Remove repository entry matching normalized path, exact name, or unique case-insensitive name."""
    reg_path = resolve_fleet_registry_path(registry_path)
    registry = load_fleet_registry(reg_path)
    if not reg_path.exists():
        return {"removed": False, "removed_entries": [], "registry_path": str(reg_path)}

    target_str = str(target).strip()
    target_key: str | None
    try:
        target_key = _norm_repo_key(target)
    except (OSError, ValueError):
        target_key = None

    repos = registry["repos"]
    match_indices: list[int] = []
    if target_key is not None:
        match_indices = [
            i for i, entry in enumerate(repos) if _norm_repo_key(entry["path"]) == target_key
        ]
    if not match_indices and target_str:
        match_indices = [
            i for i, entry in enumerate(repos) if str(entry.get("name") or "") == target_str
        ]
    if not match_indices and target_str:
        lower_target = target_str.lower()
        ci_indices = [
            i for i, entry in enumerate(repos) if str(entry.get("name") or "").lower() == lower_target
        ]
        if len(ci_indices) == 1:
            match_indices = ci_indices

    if not match_indices:
        return {"removed": False, "removed_entries": [], "registry_path": str(reg_path)}

    idx_set = set(match_indices)
    removed_entries = [dict(repos[i]) for i in match_indices]
    registry["repos"] = [entry for i, entry in enumerate(repos) if i not in idx_set]
    _atomic_write_json(reg_path, registry)
    return {
        "removed": True,
        "removed_entries": removed_entries,
        "registry_path": str(reg_path),
    }


def list_fleet_repos(*, registry_path: str | Path | None = None) -> dict[str, Any]:
    """List all registered fleet repositories annotated with live `exists` directory status."""
    reg_path = resolve_fleet_registry_path(registry_path)
    registry = load_fleet_registry(reg_path)
    items: list[dict[str, Any]] = []
    for entry in registry["repos"]:
        item = dict(entry)
        item["exists"] = Path(entry["path"]).is_dir()
        items.append(item)
    return {
        "version": registry["version"],
        "registry_path": str(reg_path),
        "repos": items,
    }


_V2_DEFAULT_SECTIONS: dict[str, dict[str, Any]] = {
    "v2_api": {
        "enabled": True,
        "stability_contract": "strict",
        "export_manifest_on_onboard": False,
    },
    "release_train": {
        "enabled": True,
        "auto_merge_disjoint_green": True,
        "require_ci_green": True,
        "max_batch_size": 6,
    },
    "contributor_economy": {
        "enabled": False,
        "attribution_mode": "pr_and_issue",
        "require_disjoint_ownership": True,
    },
}

_LEGACY_HELIUM_MODEL_MAP: dict[str, str] = {
    "helium-low": "gemini-helium-low",
    "helium-medium": "gemini-helium-medium",
    "helium-high": "gemini-helium-medium",
}


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write raw bytes atomically using a sibling temp file + `os.replace()`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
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


def migrate_to_v2(
    repo_dir: str | Path,
    *,
    dry_run: bool = False,
    upgrade_helium_defaults: bool = False,
) -> dict[str, Any]:
    """Migrate `.ops/fractalpus.json` from v1.0 (or pre-v2) to v2.0 with atomic v1 backup."""
    repo_path = Path(repo_dir)
    ops_dir = repo_path / ".ops"
    config_path = ops_dir / MODERN_CONFIG_NAME
    backup_path = ops_dir / V1_BACKUP_NAME

    if not config_path.is_file():
        return {
            "ok": False,
            "status": "missing_config",
            "dry_run": dry_run,
            "changed": False,
            "from_schema": "",
            "to_schema": V2_SCHEMA_VERSION,
            "backup_path": str(backup_path) if backup_path.exists() else None,
            "rolled_back": False,
            "changes": [],
            "warnings": [f"Config file not found: {config_path}"],
            "config_path": str(config_path),
        }

    try:
        original_bytes = config_path.read_bytes()
        raw_text = original_bytes.decode("utf-8-sig")
        parsed = json.loads(raw_text)
    except Exception as exc:
        return {
            "ok": False,
            "status": "invalid_json",
            "dry_run": dry_run,
            "changed": False,
            "from_schema": "",
            "to_schema": V2_SCHEMA_VERSION,
            "backup_path": str(backup_path) if backup_path.exists() else None,
            "rolled_back": False,
            "changes": [],
            "warnings": [f"Invalid JSON in {config_path}: {exc}"],
            "config_path": str(config_path),
        }

    if not isinstance(parsed, dict):
        return {
            "ok": False,
            "status": "invalid_json",
            "dry_run": dry_run,
            "changed": False,
            "from_schema": "",
            "to_schema": V2_SCHEMA_VERSION,
            "backup_path": str(backup_path) if backup_path.exists() else None,
            "rolled_back": False,
            "changes": [],
            "warnings": [f"Expected JSON object in {config_path}, got {type(parsed).__name__}"],
            "config_path": str(config_path),
        }

    from_schema = str(parsed.get("schema_version") or CURRENT_SCHEMA_VERSION)
    updated = copy.deepcopy(parsed)
    changes: list[str] = []
    warnings: list[str] = []

    if updated.get("schema_version") != V2_SCHEMA_VERSION:
        updated["schema_version"] = V2_SCHEMA_VERSION
        changes.append(f"updated:schema_version:{from_schema}->{V2_SCHEMA_VERSION}")

    updated, backfill_changes = _additive_deep_merge(
        updated, _V2_DEFAULT_SECTIONS, tag="added"
    )
    changes.extend(backfill_changes)

    if upgrade_helium_defaults and isinstance(updated.get("models"), dict):
        models_dict = updated["models"]
        for role_key, model_val in list(models_dict.items()):
            if isinstance(model_val, str) and model_val in _LEGACY_HELIUM_MODEL_MAP:
                new_val = _LEGACY_HELIUM_MODEL_MAP[model_val]
                models_dict[role_key] = new_val
                changes.append(f"upgraded_helium:models.{role_key}:{model_val}->{new_val}")

    if not changes:
        return {
            "ok": True,
            "status": "already_v2",
            "dry_run": dry_run,
            "changed": False,
            "from_schema": from_schema,
            "to_schema": V2_SCHEMA_VERSION,
            "backup_path": str(backup_path) if backup_path.exists() else None,
            "rolled_back": False,
            "changes": [],
            "warnings": warnings,
            "config_path": str(config_path),
        }

    if not dry_run:
        if not backup_path.exists():
            _atomic_write_bytes(backup_path, original_bytes)
        _atomic_write_json(config_path, updated)

    return {
        "ok": True,
        "status": "dry_run" if dry_run else "migrated",
        "dry_run": dry_run,
        "changed": True,
        "from_schema": from_schema,
        "to_schema": V2_SCHEMA_VERSION,
        "backup_path": str(backup_path),
        "rolled_back": False,
        "changes": changes,
        "warnings": warnings,
        "config_path": str(config_path),
    }


def rollback_migration(
    repo_dir: str | Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Restore `.ops/fractalpus.json` byte-for-byte from `.ops/fractalpus.json.v1.bak`."""
    repo_path = Path(repo_dir)
    ops_dir = repo_path / ".ops"
    config_path = ops_dir / MODERN_CONFIG_NAME
    backup_path = ops_dir / V1_BACKUP_NAME

    if not backup_path.is_file():
        return {
            "ok": False,
            "status": "missing_backup",
            "dry_run": dry_run,
            "changed": False,
            "from_schema": "",
            "to_schema": "",
            "backup_path": None,
            "rolled_back": False,
            "warnings": [f"Backup file not found: {backup_path}"],
            "config_path": str(config_path),
        }

    backup_bytes = backup_path.read_bytes()
    current_bytes = config_path.read_bytes() if config_path.is_file() else b""
    changed = current_bytes != backup_bytes

    from_schema = ""
    if config_path.is_file():
        current_data, _ = _read_json_dict(config_path)
        if current_data and isinstance(current_data.get("schema_version"), str):
            from_schema = current_data["schema_version"]

    to_schema = ""
    backup_data, _ = _read_json_dict(backup_path)
    if backup_data and isinstance(backup_data.get("schema_version"), str):
        to_schema = backup_data["schema_version"]

    if not dry_run and changed:
        _atomic_write_bytes(config_path, backup_bytes)

    return {
        "ok": True,
        "status": "dry_run" if dry_run else ("rolled_back" if changed else "already_restored"),
        "dry_run": dry_run,
        "changed": changed,
        "from_schema": from_schema,
        "to_schema": to_schema,
        "backup_path": str(backup_path),
        "rolled_back": False if dry_run else changed,
        "warnings": [],
        "config_path": str(config_path),
    }
