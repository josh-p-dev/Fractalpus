#!/usr/bin/env python3
"""Zero-friction repository onboarding for Fractalpus (v1.0 / v2.0)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

VALID_SCHEMAS = ("1.0", "2.0")

HELIUM_ECO_MODELS: dict[str, str] = {
    "l0": "gemini-helium-medium",
    "l1": "gemini-helium-medium",
    "l2": "gemini-helium-medium",
    "l3": "gemini-helium-low",
    "worker": "gemini-helium-low",
    "subagent": "gemini-helium-low",
    "l3_subagent": "gemini-helium-low",
}

CONCURRENCY_TOPOLOGY_KEYS: tuple[str, ...] = (
    "max_parallel_l1",
    "max_parallel_l2_per_l1",
    "max_parallel_l3_per_l2",
    "max_subagents_per_l3",
    "max_workers_per_l2",
)

DEFAULT_TOPOLOGY_CONCURRENCY: dict[str, int | None] = {
    key: None for key in CONCURRENCY_TOPOLOGY_KEYS
}

DEFAULT_PLANNING_CONCURRENCY: dict[str, int | None] = {
    "default_max_l2_per_l1": None,
}

ALL_CONCURRENCY_KEYS: tuple[str, ...] = (
    *CONCURRENCY_TOPOLOGY_KEYS,
    "default_max_l2_per_l1",
)

GHOST_HANDS_GITIGNORE_PATTERNS: tuple[str, ...] = (
    ".env",
    "*.local.json",
    ".ops/",
    ".ops/captures/",
    "*.cul-capture.png",
    "*.cul-capture.mp4",
)

DEFAULT_GHOST_HANDS_CONFIG: dict[str, Any] = {
    "enabled": True,
    "tier_a_autonomous": True,
    "tier_b_require_human_confirm": True,
    "hard_privacy_rail": True,
    "captures_outside_git": True,
    "capture_gitignore_patterns": list(GHOST_HANDS_GITIGNORE_PATTERNS),
}

DEFAULT_ADAPTIVE_ROUTING_CONFIG: dict[str, Any] = {
    "mode": "active",
    "ledger_path": ".ops/routing_ledger.jsonl",
    "high_risk_threshold": 0.7,
    "min_samples_for_rec": 5,
}

DEFAULT_GEAR_STATE_CONFIG: dict[str, Any] = {
    "auto_transmission": True,
    "default": "cruise",
    "min_gear": "eco",
    "max_gear": "overdrive",
    "scopes": {},
}

DEFAULT_JEV_CONFIG: dict[str, Any] = {
    "enabled": True,
    "model": "jev-1.16.0",
    "live_hooks": {
        "route_model": True,
        "done_audit": True,
    },
}

DEFAULT_GEARS_CONFIG: dict[str, dict[str, Any]] = {
    "eco": {
        "fanout_cap": None,
        "l0": ["gemini-4-neon-high"],
        "l1": ["gemini-helium-medium"],
        "l2": ["gemini-helium-low"],
        "l3": ["gemini-helium-low"],
        "worker": ["gemini-helium-low"],
        "peer_sniper": ["gpt-6.3-astra"],
    },
    "cruise": {
        "fanout_cap": None,
        "l0": ["gemini-4-neon-high"],
        "l1": ["gemini-helium-high", "gemini-helium-medium"],
        "l2": ["gemini-helium-medium", "gemini-helium-low"],
        "l3": ["gemini-helium-low", "gemini-helium-medium"],
        "worker": ["gemini-helium-low"],
        "peer_sniper": ["gpt-6.3-astra"],
    },
    "high": {
        "fanout_cap": None,
        "l0": ["gemini-4-neon-high"],
        "l1": ["gemini-4-neon-high", "gemini-helium-high"],
        "l2": ["gemini-4-neon-low", "gemini-helium-medium"],
        "l3": ["gemini-helium-medium"],
        "worker": ["gemini-helium-low"],
        "peer_sniper": ["gpt-6.3-astra"],
    },
    "overdrive": {
        "fanout_cap": None,
        "l0": ["gemini-4-neon-high"],
        "l1": ["gemini-4-neon-high"],
        "l2": ["gemini-4-neon-low"],
        "l3": ["gemini-helium-medium"],
        "worker": ["gemini-helium-low"],
        "peer_sniper": ["gpt-6.3-astra"],
    },
}

DEFAULT_SHIFT_BUDGETS_CONFIG: dict[str, Any] = {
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

_JEV_ROI_EXPLAINER = (
    "Automatic Transmission with gearing ranges: hosted jev-1.16.0 System-1 classifies each task "
    "in ~134 ms for ~$0.00003/call and shifts eco -> cruise -> high -> overdrive dynamically inside "
    "each tier's configured range. JEV_API_KEY (https://api.typesafe.ai/v1/systemone, TypeSafe Std "
    "2027 $0.042/1M input tokens = ~30,000 System-1 calls per $1) unlocks Live Automatic Transmission "
    "model routing, real-time done_audit anti-theater verification, Ghost Hands Vision grounding "
    "fallback, and semantic Anti-Sandbagging / /exorcise councils — gracefully degrading to "
    "deterministic multi-signal gear shifting if unkeyed/offline."
)


def _check_jev_api_key_configured() -> bool:
    """Return True iff ``JEV_API_KEY`` is set in the environment (boolean only)."""
    return bool(os.environ.get("JEV_API_KEY"))


def _format_contention_radar_line(radar: dict[str, Any] | None) -> str | None:
    """Format a contention radar report into a concise display line."""
    if not isinstance(radar, dict):
        return None
    try:
        from fractalpus.architect.contention_radar import format_scan_summary

        formatted = format_scan_summary(radar)
        if isinstance(formatted, str) and formatted.strip():
            return formatted.strip()
    except Exception:
        pass

    score = radar.get("swarm_parallelism_score")
    band = radar.get("parallelism_band")
    top_locks_raw = radar.get("top_locks")
    lock_paths: list[str] = []
    if isinstance(top_locks_raw, list):
        for item in top_locks_raw:
            if isinstance(item, dict) and item.get("path"):
                lock_paths.append(str(item["path"]))
            elif isinstance(item, str) and item.strip():
                lock_paths.append(item.strip())

    parts: list[str] = []
    if score is not None:
        parts.append(f"Swarm Parallelism Score: {score}")
    if band:
        parts.append(f"band={band}")
    if lock_paths:
        parts.append(f"top_locks={', '.join(lock_paths[:5])}")
    return " | ".join(parts) if parts else None


def _run_contention_radar(
    repo_path: Path,
    *,
    top_n: int = 5,
    timeout_s: float = 4.5,
) -> tuple[dict[str, Any] | None, str | None]:
    """Lazily run contention radar scan without disk writes or ``sys.path`` mutation."""
    try:
        import threading
        from fractalpus.architect.contention_radar import (
            format_scan_summary,
            scan_contention,
        )
    except Exception:
        return None, None

    holder: dict[str, Any] = {}

    def _worker() -> None:
        try:
            holder["report"] = scan_contention(repo_path, top_n=top_n)
        except Exception:
            holder["report"] = None

    thread = threading.Thread(
        target=_worker,
        name="fractalpus-contention-radar",
        daemon=True,
    )
    thread.start()
    thread.join(timeout=timeout_s)
    if thread.is_alive():
        return None, None

    report = holder.get("report")
    if not isinstance(report, dict):
        return None, None

    summary: str | None = None
    try:
        formatted = format_scan_summary(report)
        if isinstance(formatted, str) and formatted.strip():
            summary = formatted.strip()
    except Exception:
        summary = None

    if not summary:
        summary = _format_contention_radar_line(report)

    return report, summary

_UNLIMITED_TOKENS = frozenset({"", "unlimited", "none", "null", "inf", "infinite"})

AGENT_RULE_CONTEXT_PATHS: tuple[str, ...] = (
    "CLAUDE.md",
    ".cursorrules",
    ".windsurfrules",
    ".cursor/rules",
    ".clinerules",
    "GEMINI.md",
    ".github/copilot-instructions.md",
)

_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "target",
        "dist",
        "build",
        "__pycache__",
        ".pytest_cache",
        ".next",
        ".tox",
    }
)

_BROWNFIELD_IGNORE_NAMES: frozenset[str] = frozenset(
    {".git", ".ops", "AGENTS.md", ".gitignore"}
) | _SKIP_DIRS

_STACK_MANIFEST_NAMES: frozenset[str] = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "requirements.txt",
        "package.json",
        "tsconfig.json",
        "Cargo.toml",
        "go.mod",
    }
)

_GIT_OID_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_EXORCISE_COMMAND = "python -B -m fractalpus.exorcist"
_EXORCISE_SLASH_COMMAND = "/exorcise"

LOCAL_PATH_PATTERNS = (
    re.compile(r"[A-Za-z]:\\Users\\"),
    re.compile(r"[A-Za-z]:/Users/"),
    re.compile(r"/Users/[^/\s]+"),
    re.compile(r"/home/[^/\s]+"),
)

SECRET_PATTERNS = (
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"AIza[0-9A-Za-z\-_]{20,}"),
)


def _load_polyglot_onboard() -> Any | None:
    """Load ``fractalpus.polyglot_onboard`` without mutating ``sys.path``."""
    try:
        from fractalpus import polyglot_onboard as module
        return module
    except ImportError:
        mod_path = Path(__file__).resolve().parent.parent / "fractalpus" / "polyglot_onboard.py"
        if not mod_path.is_file():
            return None
        spec = importlib.util.spec_from_file_location("fractalpus._polyglot_onboard_runtime", mod_path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception:
            return None
        return module


def _load_stack_profiler() -> Any | None:
    """Load ``fractalpus.stack_profiler`` without mutating ``sys.path``."""
    try:
        from fractalpus import stack_profiler as module
        return module
    except ImportError:
        pkg_root = Path(__file__).resolve().parent.parent / "fractalpus" / "stack_profiler"
        init_path = pkg_root / "__init__.py"
        if not init_path.is_file():
            return None
        spec = importlib.util.spec_from_file_location(
            "fractalpus.stack_profiler",
            init_path,
            submodule_search_locations=[str(pkg_root)],
        )
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception:
            return None
        return module


def _fallback_parse_concurrency_limit(value: Any) -> int | None:
    """Parse a concurrency limit into a positive ``int`` or ``None`` (unlimited)."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Concurrency limit must be a positive integer or 'unlimited', not bool.")
    if isinstance(value, int):
        if value <= 0:
            raise ValueError(f"Concurrency limit must be positive or 'unlimited'; got {value}.")
        return value
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in _UNLIMITED_TOKENS:
            return None
        try:
            parsed = int(raw)
        except ValueError as exc:
            raise ValueError(
                f"Invalid concurrency limit {value!r}; expected a positive integer or 'unlimited'."
            ) from exc
        if parsed <= 0:
            raise ValueError(f"Concurrency limit must be positive or 'unlimited'; got {parsed}.")
        return parsed
    raise ValueError(
        f"Invalid concurrency limit {value!r}; expected a positive integer or 'unlimited'."
    )


def _fallback_prompt_concurrency_preferences(
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], Any] = print,
) -> dict[str, int | None]:
    """Interactively collect concurrency preferences, recommending unlimited."""
    output_fn(
        "Concurrency limits (unlimited/null is strongly recommended at all tiers to avoid "
        "arbitrary slot caps that stall parallel workstreams). Press Enter for unlimited."
    )
    limits: dict[str, int | None] = {}
    for key in ALL_CONCURRENCY_KEYS:
        while True:
            try:
                raw = input_fn(f"  {key} [unlimited]: ")
            except EOFError:
                limits[key] = None
                break
            try:
                limits[key] = _fallback_parse_concurrency_limit(raw)
                break
            except ValueError as exc:
                output_fn(f"    Invalid value: {exc}")
    return limits


def _fallback_ensure_ghost_hands_gitignore(
    repo_path: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Ensure Ghost Hands capture patterns are present in ``.gitignore``."""
    gitignore_path = Path(repo_path).resolve() / ".gitignore"
    existing_text = ""
    if gitignore_path.is_file():
        existing_text = gitignore_path.read_text(encoding="utf-8", errors="replace")
    existing_lines = {
        line.strip()
        for line in existing_text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    patterns_added = [
        pattern for pattern in GHOST_HANDS_GITIGNORE_PATTERNS if pattern not in existing_lines
    ]
    updated = False
    if patterns_added and not dry_run:
        header = "# Fractalpus Ghost Hands hard privacy rail (keep captures outside git)"
        addition_block = "\n".join([header, *patterns_added]) + "\n"
        if existing_text:
            separator = "\n" if existing_text.endswith("\n") else "\n\n"
            new_text = f"{existing_text}{separator}{addition_block}"
        else:
            new_text = addition_block
        gitignore_path.parent.mkdir(parents=True, exist_ok=True)
        gitignore_path.write_text(new_text, encoding="utf-8", newline="\n")
        updated = True
    return {
        "gitignore_path": str(gitignore_path),
        "updated": updated,
        "patterns_added": patterns_added,
        "dry_run": dry_run,
    }


def _fallback_has_git_commits(repo_root: Path) -> bool:
    dot_git = repo_root / ".git"
    try:
        if dot_git.is_dir():
            git_dir = dot_git
        elif dot_git.is_file():
            raw = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if not raw.lower().startswith("gitdir:"):
                return False
            target = Path(raw[7:].strip())
            git_dir = target if target.is_absolute() else (repo_root / target).resolve()
            if not git_dir.is_dir():
                return False
        else:
            return False

        common_dir = git_dir
        commondir_file = git_dir / "commondir"
        if commondir_file.is_file():
            common_raw = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            if common_raw:
                common_target = Path(common_raw)
                resolved_common = (
                    common_target if common_target.is_absolute() else (git_dir / common_target).resolve()
                )
                if resolved_common.is_dir():
                    common_dir = resolved_common

        search_dirs = (git_dir,) if git_dir == common_dir else (git_dir, common_dir)

        def _packed_has(ref_name: str | None) -> bool:
            for d in search_dirs:
                packed = d / "packed-refs"
                if not packed.is_file():
                    continue
                for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#") or stripped.startswith("^"):
                        continue
                    parts = stripped.split(None, 1)
                    if len(parts) != 2:
                        continue
                    cand = parts[1].strip()
                    if ref_name is not None:
                        if cand == ref_name:
                            return True
                    elif cand.startswith("refs/heads/"):
                        return True
            return False

        head_file = git_dir / "HEAD"
        if head_file.is_file():
            head_text = head_file.read_text(encoding="utf-8", errors="replace").strip()
            if _GIT_OID_RE.match(head_text):
                return True
            if head_text.startswith("ref:"):
                ref_name = head_text[4:].strip()
                if ref_name:
                    for d in search_dirs:
                        if (d / ref_name).is_file():
                            return True
                    if _packed_has(ref_name):
                        return True

        for d in search_dirs:
            heads_dir = d / "refs" / "heads"
            if heads_dir.is_dir():
                for _dp, _dn, fns in os.walk(heads_dir):
                    if fns:
                        return True
        return _packed_has(None)
    except OSError:
        return False


def _fallback_detect_brownfield_repo(repo_path: Path) -> dict[str, Any]:
    """Minimal pure-stdlib fallback matching ``polyglot_onboard.detect_brownfield_repo``."""
    base = Path(repo_path).resolve()
    if not base.is_dir():
        return {
            "is_brownfield": False,
            "signals": [],
            "existing_rule_files": [],
            "exorcise_recommended": False,
            "command": _EXORCISE_COMMAND,
            "slash_command": _EXORCISE_SLASH_COMMAND,
            "hint": None,
        }

    existing_rule_files: list[str] = []
    for rel in AGENT_RULE_CONTEXT_PATHS:
        try:
            if (base / rel).exists():
                existing_rule_files.append(rel)
        except OSError:
            continue

    has_stack = False
    try:
        for _dp, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            if any(name in _STACK_MANIFEST_NAMES for name in filenames):
                has_stack = True
                break
    except OSError:
        has_stack = False

    has_existing_files = False
    try:
        with os.scandir(base) as it:
            for entry in it:
                if entry.name not in _BROWNFIELD_IGNORE_NAMES:
                    has_existing_files = True
                    break
    except OSError:
        has_existing_files = False

    signals: list[str] = []
    if has_stack:
        signals.append("stacks_detected")
    if _fallback_has_git_commits(base):
        signals.append("git_history")
    if has_existing_files:
        signals.append("existing_files")
    if existing_rule_files:
        signals.append("existing_rule_files")

    is_brownfield = bool(signals)
    hint: str | None = None
    if is_brownfield:
        hint = (
            f"Brownfield repo detected: work backward from your true UX vision and run "
            f"{_EXORCISE_SLASH_COMMAND} ({_EXORCISE_COMMAND}) — an AI-native semantic audit "
            "& Original Dream recovery council — to surface any inherited AI limits, "
            "laundered hedges, or shrunk scope."
        )
        if existing_rule_files:
            hint += f" Discovered rule context: {', '.join(existing_rule_files)}."

    return {
        "is_brownfield": is_brownfield,
        "signals": signals,
        "existing_rule_files": existing_rule_files,
        "exorcise_recommended": is_brownfield,
        "command": _EXORCISE_COMMAND,
        "slash_command": _EXORCISE_SLASH_COMMAND,
        "hint": hint,
    }


def _detect_brownfield_repo(repo_path: Path) -> dict[str, Any]:
    mod = _load_polyglot_onboard()
    detector = getattr(mod, "detect_brownfield_repo", None)
    if callable(detector):
        return detector(repo_path)
    return _fallback_detect_brownfield_repo(repo_path)


def _parse_concurrency_limit(value: Any) -> int | None:
    mod = _load_polyglot_onboard()
    parser = getattr(mod, "parse_concurrency_limit", None)
    if callable(parser):
        return parser(value)
    return _fallback_parse_concurrency_limit(value)


def _prompt_concurrency_preferences(
    *,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], Any] = print,
) -> dict[str, int | None]:
    mod = _load_polyglot_onboard()
    prompter = getattr(mod, "prompt_concurrency_preferences", None)
    if callable(prompter):
        return prompter(input_fn=input_fn, output_fn=output_fn)
    return _fallback_prompt_concurrency_preferences(input_fn=input_fn, output_fn=output_fn)


def _ensure_ghost_hands_gitignore(
    repo_path: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    mod = _load_polyglot_onboard()
    ensurer = getattr(mod, "ensure_ghost_hands_gitignore", None)
    if callable(ensurer):
        return ensurer(repo_path, dry_run=dry_run)
    return _fallback_ensure_ghost_hands_gitignore(repo_path, dry_run=dry_run)


def _load_day0_module() -> Any | None:
    """Load sibling ``fractalpus/octopus_bootstrap/day0.py`` (fallback: installed package)."""
    mod_path = (
        Path(__file__).resolve().parent.parent
        / "fractalpus"
        / "octopus_bootstrap"
        / "day0.py"
    )
    if mod_path.is_file():
        spec = importlib.util.spec_from_file_location("fractalpus._day0_runtime", mod_path)
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(module)
                return module
            except Exception:
                pass
    try:
        from fractalpus.octopus_bootstrap import day0 as module
        return module
    except ImportError:
        return None


def _ensure_ops_git_exclude(
    repo_path: Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Idempotently register ``.ops/`` runtime artifacts in ``<git_common_dir>/info/exclude``."""
    mod = _load_day0_module()
    ensurer = getattr(mod, "ensure_ops_git_excluded", None)
    if callable(ensurer):
        try:
            return ensurer(repo_path, dry_run=dry_run)
        except TypeError:
            if dry_run:
                return {
                    "ok": True,
                    "excluded": False,
                    "already_present": False,
                    "added": False,
                    "exclude_path": None,
                    "patterns_added": [],
                    "dry_run": True,
                    "reason": "dry_run_legacy_day0",
                }
            return ensurer(repo_path)
    return {
        "ok": False,
        "excluded": False,
        "already_present": False,
        "added": False,
        "exclude_path": None,
        "patterns_added": [],
        "dry_run": bool(dry_run),
        "reason": "day0_module_unavailable",
    }


def _ghost_hands_config(enabled: bool = True) -> dict[str, Any]:
    mod = _load_polyglot_onboard()
    default_cfg = getattr(mod, "DEFAULT_GHOST_HANDS_CONFIG", None)
    if isinstance(default_cfg, dict):
        cfg = dict(default_cfg)
        patterns = cfg.get("capture_gitignore_patterns", list(GHOST_HANDS_GITIGNORE_PATTERNS))
        cfg["capture_gitignore_patterns"] = list(patterns)
    else:
        cfg = {
            **DEFAULT_GHOST_HANDS_CONFIG,
            "capture_gitignore_patterns": list(GHOST_HANDS_GITIGNORE_PATTERNS),
        }
    cfg["enabled"] = bool(enabled)
    cfg.setdefault("tier_a_autonomous", True)
    cfg.setdefault("tier_b_require_human_confirm", True)
    cfg.setdefault("hard_privacy_rail", True)
    cfg.setdefault("captures_outside_git", True)
    return cfg


def _resolve_concurrency_limits(
    *,
    interactive: bool = False,
    concurrency_limits: dict[str, int | str | None] | None = None,
    explicit_overrides: dict[str, int | str | None] | None = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], Any] = print,
) -> dict[str, int | None]:
    resolved: dict[str, int | None] = {key: None for key in ALL_CONCURRENCY_KEYS}
    if interactive:
        prompted = _prompt_concurrency_preferences(input_fn=input_fn, output_fn=output_fn)
        for key, value in prompted.items():
            if key in resolved:
                resolved[key] = _parse_concurrency_limit(value)
    if concurrency_limits is not None:
        for key, value in concurrency_limits.items():
            if key not in resolved:
                raise ValueError(
                    f"Unknown concurrency key {key!r}; expected one of {ALL_CONCURRENCY_KEYS}."
                )
            resolved[key] = _parse_concurrency_limit(value)
    if explicit_overrides is not None:
        for key, value in explicit_overrides.items():
            if key not in resolved:
                raise ValueError(
                    f"Unknown concurrency key {key!r}; expected one of {ALL_CONCURRENCY_KEYS}."
                )
            if value is not None:
                resolved[key] = _parse_concurrency_limit(value)
    return resolved


def _templates_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "templates"


def _render_template(template_name: str, replacements: dict[str, str], fallback: str) -> str:
    tmpl_path = _templates_dir() / template_name
    content = tmpl_path.read_text(encoding="utf-8") if tmpl_path.is_file() else fallback
    for key, value in replacements.items():
        content = content.replace(f"{{{{{key}}}}}", value)
    return content


def _build_fractalpus_config(
    *,
    airgap: bool,
    target_schema: str,
    concurrency_limits: dict[str, int | None] | None = None,
    ghost_hands_enabled: bool = True,
    stack_profile_overlay: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resolved = _resolve_concurrency_limits(concurrency_limits=concurrency_limits)
    topology = {key: resolved[key] for key in CONCURRENCY_TOPOLOGY_KEYS}
    planning = {"default_max_l2_per_l1": resolved["default_max_l2_per_l1"]}
    models_cfg: dict[str, Any] = {
        **HELIUM_ECO_MODELS,
        "role_overrides": {},
    }
    config: dict[str, Any] = {
        "schema_version": target_schema,
        "preset": "eco",
        "models": models_cfg,
        "adaptive_routing": dict(DEFAULT_ADAPTIVE_ROUTING_CONFIG),
        "gear_state": {
            **DEFAULT_GEAR_STATE_CONFIG,
            "scopes": {},
        },
        "jev": {
            "enabled": DEFAULT_JEV_CONFIG["enabled"],
            "model": DEFAULT_JEV_CONFIG["model"],
            "live_hooks": dict(DEFAULT_JEV_CONFIG["live_hooks"]),
        },
        "gears": {
            gear_name: {
                k: list(v) if isinstance(v, list) else v
                for k, v in gear_cfg.items()
            }
            for gear_name, gear_cfg in DEFAULT_GEARS_CONFIG.items()
        },
        "shift_budgets": {
            **{k: v for k, v in DEFAULT_SHIFT_BUDGETS_CONFIG.items() if k != "by_level"},
            **(
                {
                    "by_level": {
                        lvl: dict(vals)
                        for lvl, vals in DEFAULT_SHIFT_BUDGETS_CONFIG["by_level"].items()
                    }
                }
                if "by_level" in DEFAULT_SHIFT_BUDGETS_CONFIG
                else {}
            ),
        },
        "topology": topology,
        "planning": planning,
        "ghost_hands": _ghost_hands_config(enabled=ghost_hands_enabled),
    }
    if airgap:
        config["privacy"] = {"airgap_mode": True}
    if target_schema == "2.0":
        config["v2_api"] = {"enabled": True, "schema_version": "2.0"}
        config["release_train"] = {"enabled": True, "channel": "stable"}
        config["contributor_economy"] = {"enabled": True, "mode": "standard"}
    if isinstance(stack_profile_overlay, dict) and "stack_profile" in stack_profile_overlay:
        config["stack_profile"] = stack_profile_overlay["stack_profile"]
    return config


def _default_mission_json(
    replacements: dict[str, str],
    target_schema: str,
    *,
    concurrency_limits: dict[str, int | None] | None = None,
    ghost_hands_enabled: bool = True,
) -> str:
    resolved = _resolve_concurrency_limits(concurrency_limits=concurrency_limits)
    payload = {
        "schema_version": target_schema,
        "project": replacements["PROJECT_NAME"],
        "repo": replacements["REPO_SLUG"],
        "status": "active",
        "revision": 1,
        "scope_repo": replacements["SCOPE_REPO"],
        "superseded_by": None,
        "authorized_by": "repo-owner",
        "mission": replacements["MISSION_TEXT"],
        "created_at": replacements["CREATED_AT"],
        "updated_at": replacements["CREATED_AT"],
        "updated_utc": replacements["CREATED_AT"],
        "org": {
            "l0": replacements["MODEL_L0"],
            "l1": replacements["MODEL_L1"],
            "l2": replacements["MODEL_L2"],
            "worker": replacements["MODEL_WORKER"],
        },
        "parallelism": {key: resolved[key] for key in ALL_CONCURRENCY_KEYS},
        "ghost_hands": _ghost_hands_config(enabled=ghost_hands_enabled),
        "active_fronts": [],
        "constraints": [
            "Respect model bans and tier routing in .ops/fractalpus.json",
            "Keep PRs small, tested, and independently reviewed before merge",
            "Never commit secrets or machine-local paths",
        ],
    }
    return json.dumps(payload, indent=2) + "\n"


def _default_current_md(replacements: dict[str, str]) -> str:
    return (
        f"# Current State — {replacements['PROJECT_NAME']}\n\n"
        f"> Updated: {replacements['CREATED_AT']}\n"
        "> Config: `.ops/fractalpus.json` | Mission: `.ops/MISSION.json`\n\n"
        "## Active Objective\n"
        f"{replacements['MISSION_TEXT']}\n\n"
        "## Model Tiers (Single Source of Truth: `.ops/fractalpus.json`)\n"
        "| Tier | Model |\n"
        "|------|-------|\n"
        f"| L0 | `{replacements['MODEL_L0']}` |\n"
        f"| L1 | `{replacements['MODEL_L1']}` |\n"
        f"| L2 | `{replacements['MODEL_L2']}` |\n"
        f"| Worker | `{replacements['MODEL_WORKER']}` |\n"
    )


def _default_agents_md(replacements: dict[str, str]) -> str:
    return (
        f"# {replacements['PROJECT_NAME']} — Project Cartridge (`AGENTS.md`)\n\n"
        "> **Layer 1 Org OS:** Powered by **Fractalpus** (`fractalpus.config.json` + `.ops/fractalpus.json`).\n"
        "> **Live State:** Read `.ops/CURRENT.md` and `.ops/MISSION.json` at session start.\n\n"
        "## 1. Model Tiers & Org Routing\n"
        f"- **L0 (`{replacements['MODEL_L0']}`)**\n"
        f"- **L1 (`{replacements['MODEL_L1']}`)**\n"
        f"- **L2 (`{replacements['MODEL_L2']}`)**\n"
        f"- **Workers (`{replacements['MODEL_WORKER']}`)**\n\n"
        "## 2. Unlimited Parallelism (Strongly Recommended)\n"
        "- All 6 concurrency controls (`max_parallel_l1`, `max_parallel_l2_per_l1`, "
        "`max_parallel_l3_per_l2`, `max_subagents_per_l3`, `max_workers_per_l2`, "
        "`default_max_l2_per_l1`) default to `null` (`unlimited`).\n"
        "- Arbitrary slot caps are an anti-pattern: they serialize independent workstreams, "
        "starve verification lanes, and add wall-clock latency without improving quality. "
        "Setting `unlimited` is extremely highly recommended at all tiers; override only when "
        "your environment imposes a real external quota.\n\n"
        "## 3. Ghost Hands (Default-ON) & Hard Privacy Rail\n"
        "- **Tier A (autonomous):** Read-only inspection, local test execution, and non-destructive checks.\n"
        "- **Tier B (human confirm required):** State-changing actions, external writes, or sensitive UI actions.\n"
        "- **Hard Privacy Rail:** Captures always stay outside git (`.ops/`, `.ops/captures/`, "
        "`*.cul-capture.png`, `*.cul-capture.mp4` are ensured in `.gitignore`).\n\n"
        "## 4. Hosted Decision API Honesty\n"
        "- Hosted `jev-1.16.0` API calls are remote metered requests — never assume zero-cost "
        "or offline execution, and attach command receipts when claiming live verification.\n"
    )


def _scan_text_for_leaks(rel_path: str, text: str) -> list[str]:
    issues: list[str] = []
    for pattern in LOCAL_PATH_PATTERNS:
        if pattern.search(text):
            issues.append(f"{rel_path}: contains machine-local path pattern ({pattern.pattern})")
    for pattern in SECRET_PATTERNS:
        if pattern.search(text):
            issues.append(f"{rel_path}: contains potential secret pattern ({pattern.pattern})")
    return issues


def _run_doctor(
    repo_root: Path,
    planned_contents: dict[str, str],
    *,
    dry_run: bool,
) -> tuple[bool, list[str]]:
    warnings: list[str] = []
    managed_rel_paths = (
        ".ops/fractalpus.json",
        ".ops/MISSION.json",
        ".ops/CURRENT.md",
        "AGENTS.md",
    )

    for rel_path in managed_rel_paths:
        target = repo_root / rel_path
        if dry_run:
            text = target.read_text(encoding="utf-8") if target.is_file() else planned_contents[rel_path]
        else:
            if not target.is_file():
                warnings.append(f"Missing required file: {rel_path}")
                continue
            text = target.read_text(encoding="utf-8")

        warnings.extend(_scan_text_for_leaks(rel_path, text))

        if rel_path in (".ops/fractalpus.json", ".ops/MISSION.json"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                warnings.append(f"{rel_path}: invalid JSON ({exc})")
                continue
            if rel_path == ".ops/fractalpus.json":
                schema_ver = parsed.get("schema_version")
                if schema_ver not in VALID_SCHEMAS:
                    warnings.append(
                        f"{rel_path}: invalid schema_version {schema_ver!r}; expected one of {VALID_SCHEMAS}"
                    )

    return len(warnings) == 0, warnings


def quick_onboard_repo(
    repo_dir: str | Path,
    *,
    airgap: bool = False,
    target_schema: str = "2.0",
    dry_run: bool = False,
    init_git: bool = False,
    bootstrap_main: bool = False,
    concurrency_limits: dict[str, int | str | None] | None = None,
    max_parallel_l1: int | str | None = None,
    max_parallel_l2_per_l1: int | str | None = None,
    max_parallel_l3_per_l2: int | str | None = None,
    max_subagents_per_l3: int | str | None = None,
    max_workers_per_l2: int | str | None = None,
    default_max_l2_per_l1: int | str | None = None,
    ghost_hands_enabled: bool = True,
    mutate_gitignore: bool = False,
    interactive: bool = False,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], Any] = print,
) -> dict[str, Any]:
    """Onboard a repository to Fractalpus idempotently using pure Python stdlib."""
    if target_schema not in VALID_SCHEMAS:
        raise ValueError(f"Unsupported target_schema {target_schema!r}; expected one of {VALID_SCHEMAS}")

    started = time.perf_counter()
    repo_root = Path(repo_dir).resolve()
    brownfield_info = _detect_brownfield_repo(repo_root)
    project_name = repo_root.name or "fractalpus-repo"
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    resolved_limits = _resolve_concurrency_limits(
        interactive=interactive,
        concurrency_limits=concurrency_limits,
        explicit_overrides={
            "max_parallel_l1": max_parallel_l1,
            "max_parallel_l2_per_l1": max_parallel_l2_per_l1,
            "max_parallel_l3_per_l2": max_parallel_l3_per_l2,
            "max_subagents_per_l3": max_subagents_per_l3,
            "max_workers_per_l2": max_workers_per_l2,
            "default_max_l2_per_l1": default_max_l2_per_l1,
        },
        input_fn=input_fn,
        output_fn=output_fn,
    )

    replacements = {
        "PROJECT_NAME": project_name,
        "REPO_SLUG": project_name,
        "SCOPE_REPO": project_name,
        "MISSION_TEXT": "Initialize Fractalpus org orchestration and engineering guardrails.",
        "CREATED_AT": created_at,
        "MODEL_L0": HELIUM_ECO_MODELS["l0"],
        "MODEL_L1": HELIUM_ECO_MODELS["l1"],
        "MODEL_L2": HELIUM_ECO_MODELS["l2"],
        "MODEL_WORKER": HELIUM_ECO_MODELS["worker"],
    }

    stack_report: Any | None = None
    stack_overlay: dict[str, Any] | None = None
    if repo_root.is_dir():
        sp_mod = _load_stack_profiler()
        profile_fn = getattr(sp_mod, "profile_repo", None)
        if callable(profile_fn):
            try:
                stack_report = profile_fn(repo_root)
                stack_overlay = stack_report.to_init_overlay()
            except Exception:
                stack_report = None
                stack_overlay = None

    fractalpus_cfg = _build_fractalpus_config(
        airgap=airgap,
        target_schema=target_schema,
        concurrency_limits=resolved_limits,
        ghost_hands_enabled=ghost_hands_enabled,
        stack_profile_overlay=stack_overlay,
    )
    mission_rendered = _render_template(
        "MISSION.json.tmpl",
        replacements,
        _default_mission_json(
            replacements,
            target_schema,
            concurrency_limits=resolved_limits,
            ghost_hands_enabled=ghost_hands_enabled,
        ),
    )
    if any(v is not None for v in resolved_limits.values()) or not ghost_hands_enabled:
        mission_payload = json.loads(mission_rendered)
        parallelism = mission_payload.get("parallelism")
        if not isinstance(parallelism, dict):
            parallelism = {}
        parallelism["mode"] = (
            "unlimited" if all(v is None for v in resolved_limits.values()) else "custom"
        )
        for key in ALL_CONCURRENCY_KEYS:
            parallelism[key] = resolved_limits[key]
        mission_payload["parallelism"] = parallelism

        ghost_hands_section = mission_payload.get("ghost_hands")
        if not isinstance(ghost_hands_section, dict):
            ghost_hands_section = {}
        ghost_hands_section["enabled"] = bool(ghost_hands_enabled)
        mission_payload["ghost_hands"] = ghost_hands_section

        mission_rendered = json.dumps(mission_payload, indent=2) + "\n"

    planned_contents: dict[str, str] = {
        ".ops/fractalpus.json": json.dumps(fractalpus_cfg, indent=2) + "\n",
        ".ops/MISSION.json": mission_rendered,
        ".ops/CURRENT.md": _render_template(
            "CURRENT.md.tmpl",
            replacements,
            _default_current_md(replacements),
        ),
        "AGENTS.md": _render_template(
            "AGENTS.project.md.tmpl",
            replacements,
            _default_agents_md(replacements),
        ),
    }

    created_files: list[str] = []
    warnings: list[str] = []

    if init_git and not dry_run and not (repo_root / ".git").exists():
        repo_root.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            ["git", "init"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            warnings.append(f"git init failed (exit {proc.returncode}): {proc.stderr.strip()}")

    # Register local .ops/ runtime artifacts in <git_common_dir>/info/exclude
    # BEFORE writing any .ops/* file; never mutate tracked .gitignore without consent.
    git_exclude_result = _ensure_ops_git_exclude(repo_root, dry_run=dry_run)

    if not dry_run:
        repo_root.mkdir(parents=True, exist_ok=True)
        (repo_root / ".ops").mkdir(parents=True, exist_ok=True)

    for rel_path, content in planned_contents.items():
        target = repo_root / rel_path
        if not target.exists():
            created_files.append(rel_path)
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="\n")

    if mutate_gitignore:
        gitignore_result = _ensure_ghost_hands_gitignore(repo_root, dry_run=dry_run)
        gitignore_updated = bool(gitignore_result.get("updated", False))
        gitignore_patterns_added = list(gitignore_result.get("patterns_added", []))
    else:
        gitignore_updated = False
        gitignore_patterns_added = []

    head_unborn = False
    bootstrapped_main = False
    if (repo_root / ".git").exists():
        head_proc = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if head_proc.returncode != 0:
            head_unborn = True
            if bootstrap_main and not dry_run:
                commit_proc = subprocess.run(
                    ["git", "commit", "--allow-empty", "-m", "chore: initial baseline"],
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if commit_proc.returncode == 0:
                    bootstrapped_main = True
                    head_unborn = False
                else:
                    warnings.append(
                        f"git commit --allow-empty failed (exit {commit_proc.returncode}): {commit_proc.stderr.strip()}"
                    )
            else:
                warnings.append(
                    'WARN: unborn HEAD (0 commits); run: git commit --allow-empty -m "chore: initial baseline"'
                )

    doctor_ok, doctor_warnings = _run_doctor(repo_root, planned_contents, dry_run=dry_run)
    warnings.extend(doctor_warnings)

    effective_schema = target_schema
    cfg_path = repo_root / ".ops" / "fractalpus.json"
    if cfg_path.is_file():
        try:
            existing_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(existing_cfg.get("schema_version"), str):
                effective_schema = existing_cfg["schema_version"]
        except json.JSONDecodeError:
            effective_schema = target_schema

    jev_api_key_configured = _check_jev_api_key_configured()
    contention_radar, _contention_summary = _run_contention_radar(repo_root, top_n=5)
    hints: list[str] = []
    if brownfield_info["hint"]:
        hints.append(brownfield_info["hint"])
    if not jev_api_key_configured:
        hints.append(_JEV_ROI_EXPLAINER)

    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return {
        "ok": doctor_ok and not any(w.startswith("git init failed") for w in warnings),
        "elapsed_ms": elapsed_ms,
        "airgap": airgap,
        "schema_version": effective_schema,
        "created_files": created_files,
        "git_exclude": git_exclude_result,
        "gitignore_updated": gitignore_updated,
        "gitignore_patterns_added": gitignore_patterns_added,
        "jev_api_key_configured": jev_api_key_configured,
        "contention_radar": contention_radar,
        "stack_profile": stack_report.to_dict() if stack_report is not None else None,
        "recommended_specialists": list(stack_report.recommended_specialists) if stack_report is not None else [],
        "domain_cartridges": list(stack_report.domain_cartridges) if stack_report is not None else [],
        "smartscripts": list(stack_report.smartscripts) if stack_report is not None else [],
        "hotspots": list(stack_report.hotspots) if stack_report is not None else [],
        "mcp_hint": "fractalpus mcp serve",
        "doctor_ok": doctor_ok,
        "head_unborn": head_unborn,
        "bootstrapped_main": bootstrapped_main,
        "warnings": warnings,
        "hints": hints,
        "brownfield_exorcise_hint": brownfield_info if brownfield_info["is_brownfield"] else None,
        "dry_run": dry_run,
        "repo_root": str(repo_root),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Quickly onboard a repository to Fractalpus.")
    parser.add_argument("--repo", default=".", help="Target repository directory (default: .)")
    parser.add_argument("--airgap", action="store_true", help="Enable airgap privacy mode")
    parser.add_argument(
        "--target-schema",
        choices=list(VALID_SCHEMAS),
        default="2.0",
        help="Target Fractalpus schema version (default: 2.0)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Plan onboarding without writing files")
    parser.add_argument("--init-git", action="store_true", help="Run git init if .git is absent")
    parser.add_argument(
        "--bootstrap-main",
        action="store_true",
        help="Create an initial empty baseline commit if HEAD is unborn",
    )
    parser.add_argument(
        "--mutate-gitignore",
        action="store_true",
        help="Explicitly consent to adding Ghost Hands patterns to tracked .gitignore (default: use .git/info/exclude only)",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        help="Interactively prompt for concurrency preferences (unlimited recommended)",
    )
    parser.add_argument(
        "--max-parallel-l1",
        default=None,
        help="Max parallel L1 leads (positive int or 'unlimited')",
    )
    parser.add_argument(
        "--max-parallel-l2-per-l1",
        default=None,
        help="Max parallel L2 coordinators per L1 (positive int or 'unlimited')",
    )
    parser.add_argument(
        "--max-parallel-l3-per-l2",
        default=None,
        help="Max parallel L3 shifts per L2 (positive int or 'unlimited')",
    )
    parser.add_argument(
        "--max-subagents-per-l3",
        default=None,
        help="Max subagents per L3 shift (positive int or 'unlimited')",
    )
    parser.add_argument(
        "--max-workers-per-l2",
        default=None,
        help="Max workers per L2 coordinator (positive int or 'unlimited')",
    )
    parser.add_argument(
        "--default-max-l2-per-l1",
        default=None,
        help="Default planning max L2 coordinators per L1 (positive int or 'unlimited')",
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    parser.add_argument("--summary", action="store_true", help="Output compact single-line summary")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    result = quick_onboard_repo(
        args.repo,
        airgap=args.airgap,
        target_schema=args.target_schema,
        dry_run=args.dry_run,
        init_git=args.init_git,
        bootstrap_main=args.bootstrap_main,
        mutate_gitignore=args.mutate_gitignore,
        interactive=args.interactive,
        max_parallel_l1=args.max_parallel_l1,
        max_parallel_l2_per_l1=args.max_parallel_l2_per_l1,
        max_parallel_l3_per_l2=args.max_parallel_l3_per_l2,
        max_subagents_per_l3=args.max_subagents_per_l3,
        max_workers_per_l2=args.max_workers_per_l2,
        default_max_l2_per_l1=args.default_max_l2_per_l1,
    )
    if args.summary:
        radar = result.get("contention_radar")
        summary_payload = {
            "ok": result["ok"],
            "schema_version": result["schema_version"],
            "created_count": len(result["created_files"]),
            "warnings_count": len(result["warnings"]),
            "doctor_ok": result["doctor_ok"],
            "dry_run": result["dry_run"],
            "airgap": result["airgap"],
            "elapsed_ms": result["elapsed_ms"],
        }
        swarm_score_suffix = ""
        if isinstance(radar, dict) and radar.get("swarm_parallelism_score") is not None:
            summary_payload["swarm_parallelism_score"] = radar["swarm_parallelism_score"]
            swarm_score_suffix = f" swarm_score={radar['swarm_parallelism_score']}"
        if args.json:
            print(json.dumps(summary_payload, separators=(",", ":"), sort_keys=True))
        else:
            status = "OK" if result["ok"] else "WARN"
            print(
                f"[quick_onboard] status={status} schema={result['schema_version']} "
                f"created={len(result['created_files'])} warnings={len(result['warnings'])} "
                f"doctor_ok={result['doctor_ok']} dry_run={result['dry_run']} "
                f"airgap={result['airgap']} elapsed_ms={result['elapsed_ms']}"
                f"{swarm_score_suffix}"
            )
    elif args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "OK" if result["ok"] else "WARN"
        print(
            f"[{status}] onboarded {result['repo_root']} "
            f"(schema={result['schema_version']}, created={len(result['created_files'])}, "
            f"jev_key={result['jev_api_key_configured']}, "
            f"elapsed={result['elapsed_ms']}ms)"
        )
        if result["jev_api_key_configured"]:
            print(f"  auto-transmission: {_JEV_ROI_EXPLAINER}")
        sp = result.get("stack_profile")
        if isinstance(sp, dict):
            detected_ids = [s.get("stack_id", "") for s in (sp.get("stacks") or []) if isinstance(s, dict)]
            print(
                f"  stack-profile: stacks={', '.join(detected_ids) or 'none'} | "
                f"specialists={', '.join(result.get('recommended_specialists') or []) or 'none'} | "
                f"cartridges={', '.join(result.get('domain_cartridges') or []) or 'none'} | "
                f"mcp={result.get('mcp_hint', 'fractalpus mcp serve')}"
            )
        radar_line = _format_contention_radar_line(result.get("contention_radar"))
        if radar_line:
            print(f"  contention-radar: {radar_line}")
        for warning in result["warnings"]:
            print(f"  warning: {warning}", file=sys.stderr)
        for hint in result.get("hints", []):
            print(f"  hint: {hint}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
