"""Cross-harness capability discovery, primitive gap analysis, and bridge exporter.

Pure Python stdlib. Security guarantees:
- Never reads `.env`, credentials, tokens, or private files.
- Never emits machine-local usernames or absolute home/binary paths in reports.
- Generated cross-harness bridges are idempotent, managed-block scoped, and leak-free.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

try:
    from scripts import config_loader as _config_loader
except ImportError:
    _config_loader = None  # type: ignore[assignment]

try:
    from scripts.peer_reviewer import detect_peer_reviewers
except ImportError:
    detect_peer_reviewers = None  # type: ignore[assignment]

try:
    from scripts.config_loader import resolve_peer_reviewers_config
except ImportError:
    resolve_peer_reviewers_config = None  # type: ignore[assignment]

BRIDGE_START = "<!-- FRACTALPUS:BRIDGE:START -->"
BRIDGE_END = "<!-- FRACTALPUS:BRIDGE:END -->"

_HARNESS_SPECS: dict[str, dict[str, Any]] = {
    "antigravity": {
        "binaries": ("antigravity", "ag"),
        "repo_markers": (".antigravity",),
        "home_markers": (".antigravity",),
    },
    "codex": {
        "binaries": ("codex",),
        "repo_markers": (".codex",),
        "home_markers": (".codex",),
    },
    "claude-code": {
        "binaries": ("claude", "claude-code"),
        "repo_markers": (".claude", "CLAUDE.md"),
        "home_markers": (".claude",),
    },
    "cursor": {
        "binaries": ("cursor", "cursor-agent"),
        "repo_markers": (".cursor", ".cursorrules"),
        "home_markers": (".cursor",),
    },
    "gemini-cli": {
        "binaries": ("gemini", "gemini-cli"),
        "repo_markers": (".gemini", "GEMINI.md"),
        "home_markers": (".gemini",),
    },
    "opencode": {
        "binaries": ("opencode",),
        "repo_markers": (".opencode", "opencode.json"),
        "home_markers": (".opencode",),
    },
}

_TOOLCHAIN_SPECS: dict[str, tuple[str, ...]] = {
    "git": ("git",),
    "gh": ("gh",),
    "python": ("python", "python3"),
    "pytest": ("pytest",),
    "cargo": ("cargo",),
    "node": ("node",),
    "npm": ("npm",),
    "uv": ("uv",),
    "docker": ("docker",),
    "rustc": ("rustc",),
}

_PRIORITY_ORDER = {"p0": 0, "p1": 1, "p2": 2}

_HARNESS_BRIDGE_ALIASES: dict[str, str] = {
    "codex": "codex",
    "claude": "claude",
    "claude-code": "claude",
    "cursor": "cursor",
    "generic": "generic",
    "agents": "generic",
}

_MANAGED_BRIDGE_BODY = """\
### Fractalpus Cross-Harness Bridge

- **Source of truth:** Read `AGENTS.md` (repo rules) and `.ops/fractalpus.json` (model tiers & topology) before dispatching work.
- **Live state:** Inspect `.ops/CURRENT.md` and `.ops/MISSION.json` (`status == "active"`, matching `scope_repo`, `superseded_by == null`).
- **Topology & Safety:** Use disjoint file ownership, feature branches -> PR -> merge (no force-push, no `--no-verify`, no direct `main` push), and zero secrets or machine-local paths in commits.
- **Verification:** Separate receipts from deductions (`unit_verified` != `live_verified`). Run deterministic tests before marking work done.
- **CLI Entry Points:** `fractalpus doctor`, `fractalpus discover`, `fractalpus models show`, `fractalpus oss-shield`.
"""


_JSON_CACHE: dict[str, tuple[int, int, dict[str, Any]]] = {}


def _read_json_safe(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
    except OSError:
        return {}
    if not stat.S_ISREG(st.st_mode):
        return {}
    cache_key = str(path)
    cached = _JSON_CACHE.get(cache_key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return dict(cached[2])
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        result = data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}
    if len(_JSON_CACHE) >= 128:
        _JSON_CACHE.clear()
    _JSON_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, result)
    return dict(result)


_PY_SCAN_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".ops",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "target",
    "dist",
    "build",
    ".tox",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".next",
})

_PYTHON_MARKERS: frozenset[str] = frozenset({
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
})
_NODE_MARKERS: frozenset[str] = frozenset({
    "package.json",
    "tsconfig.json",
})
_NODE_EXTS: tuple[str, ...] = (".ts", ".tsx", ".js", ".mjs")


def _deep_merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_dicts(merged[key], val)
        else:
            merged[key] = val
    return merged


def _normalize_git_repo_root(repo_root: Path) -> Path:
    """Normalize a path inside a git repository or linked worktree to its top-level root."""
    cur = Path(repo_root).expanduser().resolve()
    if cur.is_file():
        cur = cur.parent
    for anc in (cur, *cur.parents):
        if (anc / ".git").exists():
            return anc
    if os.environ.get("GIT_DIR") or os.environ.get("GIT_WORK_TREE"):
        try:
            proc = subprocess.run(
                ["git", "-C", str(cur), "rev-parse", "--show-toplevel"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return Path(proc.stdout.strip()).resolve()
        except (OSError, subprocess.SubprocessError):
            pass
    return cur


_PRIMARY_REPO_ROOT_CACHE: dict[tuple[str, int | None, str], Path | None] = {}


def _resolve_primary_repo_root_safe(repo_root: Path) -> Path | None:
    """Resolve the primary repo root for a linked worktree, if applicable."""
    norm_root = _normalize_git_repo_root(repo_root)
    dot_git = norm_root / ".git"
    git_dir_env = os.environ.get("GIT_DIR") or ""
    if not dot_git.is_file() and not git_dir_env:
        return None
    try:
        dot_git_mtime_ns: int | None = dot_git.stat().st_mtime_ns
    except OSError:
        dot_git_mtime_ns = None
    cache_key = (str(norm_root), dot_git_mtime_ns, git_dir_env)
    if cache_key in _PRIMARY_REPO_ROOT_CACHE:
        return _PRIMARY_REPO_ROOT_CACHE[cache_key]

    result: Path | None = None
    primary_fn = getattr(_config_loader, "resolve_primary_repo_root", None) if _config_loader is not None else None
    if callable(primary_fn):
        try:
            primary = primary_fn(norm_root)
            if primary is not None:
                p = Path(primary).resolve()
                if p != norm_root and p.is_dir():
                    result = p
        except Exception:
            pass
    if result is None and dot_git.is_file():
        try:
            proc = subprocess.run(
                ["git", "-C", str(norm_root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw_common = Path(proc.stdout.strip())
                common_dir = raw_common.resolve() if raw_common.is_absolute() else (norm_root / raw_common).resolve()
                if common_dir.is_dir() and common_dir.name == ".git":
                    candidate = common_dir.parent
                    if candidate != norm_root and (candidate / ".git").is_dir():
                        result = candidate
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    if len(_PRIMARY_REPO_ROOT_CACHE) >= 128:
        _PRIMARY_REPO_ROOT_CACHE.clear()
    _PRIMARY_REPO_ROOT_CACHE[cache_key] = result
    return result


def _resolve_ops_dir(repo_root: Path, *, filename: str | None = None) -> Path:
    """Resolve ``.ops/`` for a repo or linked worktree, preferring worktree-local overrides.

    Uses ``scripts.config_loader.resolve_ops_root`` when available; otherwise falls back
    to worktree-aware ``--git-common-dir`` / ``resolve_primary_repo_root`` resolution.
    """
    norm_root = _normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    local_ops = norm_root / ".ops"
    if not (norm_root / ".git").is_file() and not os.environ.get("GIT_DIR"):
        return local_ops

    external_resolver = getattr(_config_loader, "resolve_ops_root", None) if _config_loader is not None else None
    if callable(external_resolver):
        try:
            resolved = external_resolver(norm_root, filename=filename)
            if resolved is not None:
                return Path(resolved)
        except Exception:
            pass

    if filename is not None and (local_ops / filename).exists():
        return local_ops

    primary_root = _resolve_primary_repo_root_safe(norm_root)
    if primary_root is not None:
        primary_ops = primary_root / ".ops"
        if filename is not None:
            if (primary_ops / filename).exists():
                return primary_ops
        else:
            if not local_ops.is_dir() and primary_ops.is_dir():
                return primary_ops
            if local_ops.is_dir():
                return local_ops

    return local_ops


def _read_effective_ops_config(repo_root: Path) -> dict[str, Any]:
    """Read ``.ops/fractalpus.json``, merging primary and worktree-local overrides if both exist."""
    norm_root = _normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    resolved_ops = _resolve_ops_dir(norm_root, filename="fractalpus.json")
    resolved_cfg = _read_json_safe(resolved_ops / "fractalpus.json")
    primary_root = _resolve_primary_repo_root_safe(norm_root)
    if primary_root is not None and resolved_ops == norm_root / ".ops":
        primary_cfg = _read_json_safe(primary_root / ".ops" / "fractalpus.json")
        if primary_cfg and resolved_cfg:
            return _deep_merge_dicts(primary_cfg, resolved_cfg)
        return resolved_cfg or primary_cfg
    return resolved_cfg


def resolve_repo_config_version(repo_root: Path) -> dict[str, str]:
    """Resolve config and lock version metadata via worktree-aware ``.ops/`` inheritance."""
    norm_root = _normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    cfg = _read_effective_ops_config(norm_root)
    lock_ops = _resolve_ops_dir(norm_root, filename="fractalpus.lock.json")
    lock = _read_json_safe(lock_ops / "fractalpus.lock.json")

    schema_ver = str(cfg.get("schema_version") or "").strip()
    lock_ver = str(
        lock.get("installed_version")
        or lock.get("lock_version")
        or lock.get("version")
        or ""
    ).strip()
    lock_schema_ver = str(lock.get("schema_version") or "").strip()

    return {
        "schema_version": schema_ver,
        "lock_version": lock_ver,
        "lock_schema_version": lock_schema_ver,
    }


def probe_worktree_gc_subsystem(
    repo_root: Path | None = None,
    *,
    find_spec: Callable[[str], Any] = importlib.util.find_spec,
) -> dict[str, Any]:
    """Probe wheel-safe availability of the packaged ``fractalpus.worktree_ops`` subsystem."""
    _ = repo_root
    spec = None
    try:
        spec = find_spec("fractalpus.worktree_ops")
    except (ImportError, ValueError, ModuleNotFoundError):
        spec = None
    sibling_exists = (Path(__file__).resolve().parent / "worktree_ops.py").is_file()
    available = spec is not None or sibling_exists
    return {
        "available": available,
        "enabled": available,
        "host_supported": True,
        "reason": "module present" if available else "module not found",
        "module": "fractalpus.worktree_ops",
    }


def _scan_repo_languages(
    repo_root: Path,
    *,
    max_depth: int = 3,
    max_entries: int = 2000,
) -> dict[str, bool]:
    """Detect Python, Rust, Node/TS, and Go across bounded nested directories."""
    found = {
        "python": False,
        "rust": False,
        "node_ts": False,
        "go": False,
    }
    queue: deque[tuple[Path, int]] = deque([(repo_root, 0)])
    visited = 0
    while queue and visited < max_entries:
        current, depth = queue.popleft()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    visited += 1
                    if visited > max_entries:
                        return found
                    name = entry.name
                    try:
                        if entry.is_file(follow_symlinks=False):
                            if not found["python"] and (name in _PYTHON_MARKERS or name.endswith(".py")):
                                found["python"] = True
                            if not found["rust"] and (name == "Cargo.toml" or name.endswith(".rs")):
                                found["rust"] = True
                            if not found["node_ts"] and (name in _NODE_MARKERS or name.endswith(_NODE_EXTS)):
                                found["node_ts"] = True
                            if not found["go"] and (name == "go.mod" or name.endswith(".go")):
                                found["go"] = True
                            if all(found.values()):
                                return found
                        elif depth < max_depth and name not in _PY_SCAN_SKIP_DIRS:
                            if entry.is_dir(follow_symlinks=False):
                                queue.append((Path(entry.path), depth + 1))
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def _has_python_source(
    repo_root: Path,
    *,
    max_depth: int = 3,
    max_entries: int = 2000,
) -> bool:
    """Return True if any Python manifest or ``.py`` file exists within bounded limits."""
    return _scan_repo_languages(repo_root, max_depth=max_depth, max_entries=max_entries)["python"]


def _detect_repo_signals(repo_root: Path) -> dict[str, Any]:
    workflows_dir = repo_root / ".github" / "workflows"
    workflow_files: list[str] = []
    if workflows_dir.is_dir():
        workflow_files = sorted(
            p.name
            for p in workflows_dir.iterdir()
            if p.is_file() and p.suffix in {".yml", ".yaml"}
        )

    lang_flags = _scan_repo_languages(repo_root)
    is_python = lang_flags["python"]
    is_rust = lang_flags["rust"]
    is_node = lang_flags["node_ts"]
    is_go = lang_flags["go"]

    languages: list[str] = []
    if is_python:
        languages.append("python")
    if is_rust:
        languages.append("rust")
    if is_node:
        languages.append("node_ts")
    if is_go:
        languages.append("go")

    has_ops_config = (_resolve_ops_dir(repo_root, filename="fractalpus.json") / "fractalpus.json").is_file()
    has_agents_md = (repo_root / "AGENTS.md").is_file()
    has_graveyard = (_resolve_ops_dir(repo_root, filename="graveyard.jsonl") / "graveyard.jsonl").is_file()
    has_routing_ledger = (_resolve_ops_dir(repo_root, filename="routing_ledger.jsonl") / "routing_ledger.jsonl").is_file()

    return {
        "languages": languages,
        "python": is_python,
        "rust": is_rust,
        "node_ts": is_node,
        "go": is_go,
        "github_actions": bool(workflow_files),
        "workflow_count": len(workflow_files),
        "workflow_files": workflow_files,
        "fractalpus_cartridge": has_ops_config and has_agents_md,
        "has_ops_config": has_ops_config,
        "has_agents_md": has_agents_md,
        "has_graveyard": has_graveyard,
        "has_routing_ledger": has_routing_ledger,
    }


def probe_environment(
    repo_root: Path,
    *,
    probe_bin: Callable[[str], str | None] = shutil.which,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Probe available agent harnesses, developer toolchains, and repo signals.

    Never reads secrets/credentials and never emits absolute machine or home paths.
    """
    root = Path(repo_root).expanduser().resolve()
    home = Path(home_dir).expanduser().resolve() if home_dir is not None else Path.home()

    harnesses: dict[str, dict[str, Any]] = {}
    for name, spec in _HARNESS_SPECS.items():
        found_bin: str | None = None
        for candidate in spec["binaries"]:
            if probe_bin(candidate):
                found_bin = candidate
                break
        repo_markers = [m for m in spec["repo_markers"] if (root / m).exists()]
        home_markers = [m for m in spec["home_markers"] if (home / m).exists()]
        detected = bool(found_bin or repo_markers or home_markers)
        harnesses[name] = {
            "detected": detected,
            "binary_available": found_bin is not None,
            "binary_name": found_bin,
            "repo_markers": sorted(repo_markers),
            "home_markers_present": sorted(home_markers),
        }

    toolchains: dict[str, dict[str, Any]] = {}
    for name, candidates in _TOOLCHAIN_SPECS.items():
        found_bin = None
        for candidate in candidates:
            if probe_bin(candidate):
                found_bin = candidate
                break
        toolchains[name] = {
            "available": found_bin is not None,
            "binary_name": found_bin,
        }

    repo_signals = _detect_repo_signals(root)
    repo_config_version = resolve_repo_config_version(root)
    subsystems = {
        "worktree_gc": probe_worktree_gc_subsystem(root),
    }
    detected_harnesses = sorted(k for k, v in harnesses.items() if v["detected"])
    available_toolchains = sorted(k for k, v in toolchains.items() if v["available"])

    return {
        "schema_version": "1.0",
        "repo_name": root.name,
        "repo_config_version": repo_config_version,
        "harnesses": harnesses,
        "detected_harnesses": detected_harnesses,
        "toolchains": toolchains,
        "available_toolchains": available_toolchains,
        "repo_signals": repo_signals,
        "subsystems": subsystems,
    }


def _workflow_text_blob(repo_root: Path, workflow_files: list[str]) -> str:
    parts: list[str] = []
    workflows_dir = repo_root / ".github" / "workflows"
    for fname in workflow_files:
        try:
            parts.append((workflows_dir / fname).read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
    return "\n".join(parts).lower()


def analyze_primitive_gaps(
    repo_root: Path,
    env_probe: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Identify missing or under-utilized Fractalpus primitives in ``repo_root``."""
    root = Path(repo_root).expanduser().resolve()
    probe = env_probe if isinstance(env_probe, dict) else probe_environment(root)
    signals = probe.get("repo_signals") if isinstance(probe.get("repo_signals"), dict) else _detect_repo_signals(root)
    cfg = _read_effective_ops_config(root)
    agents_text = ""
    agents_path = root / "AGENTS.md"
    if agents_path.is_file():
        try:
            agents_text = agents_path.read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            agents_text = ""
    workflow_files = list(signals.get("workflow_files") or [])
    wf_blob = _workflow_text_blob(root, workflow_files)

    gaps: list[dict[str, Any]] = []

    def _add(
        priority: str,
        primitive: str,
        status: str,
        rationale: str,
        evidence: str,
        recommended_command: str,
    ) -> None:
        gaps.append(
            {
                "priority": priority,
                "primitive": primitive,
                "status": status,
                "rationale": rationale,
                "evidence": evidence,
                "recommended_command": recommended_command,
            }
        )

    # 1. oss_shield
    if "oss-shield" in wf_blob or "oss_shield" in wf_blob:
        _add(
            "p2",
            "oss_shield",
            "configured",
            "OSS leakage shield is wired in GitHub Actions workflows.",
            "workflow references oss-shield",
            "fractalpus oss-shield",
        )
    else:
        _add(
            "p0",
            "oss_shield",
            "missing",
            "No CI workflow runs OSS leakage shield checks against secrets or local paths.",
            "not found in .github/workflows/",
            "fractalpus oss-shield",
        )

    # 2. symbol_guard
    if "symbol_guard" in wf_blob or "symbol_guard" in agents_text or (cfg.get("symbol_guard") or {}).get("enabled"):
        _add(
            "p2",
            "symbol_guard",
            "configured",
            "symbol_guard is referenced in repo configuration or workflows.",
            "configured in AGENTS.md/.ops/fractalpus.json/workflows",
            "fractalpus doctor",
        )
    else:
        _add(
            "p1",
            "symbol_guard",
            "under_utilized",
            "No symbol_guard reference found to guard public API signatures across PRs.",
            "not referenced in .ops/fractalpus.json or AGENTS.md",
            "fractalpus doctor",
        )

    # 3. worktree_gc (implemented in fractalpus/worktree_ops.py)
    wt_gc_ops = _resolve_ops_dir(root, filename="worktree_gc.json")
    if "worktree" in wf_blob or (wt_gc_ops / "worktree_gc.json").is_file():
        _add(
            "p2",
            "worktree_gc",
            "configured",
            "Worktree garbage collection (fractalpus/worktree_ops.py) is active or configured.",
            "worktree gc configuration present",
            "fractalpus worktree gc --dry-run",
        )
    else:
        _add(
            "p2",
            "worktree_gc",
            "under_utilized",
            "Run periodic worktree garbage collection (fractalpus/worktree_ops.py) to prevent stale checkout buildup.",
            "no worktree gc marker found",
            "fractalpus worktree gc --dry-run",
        )

    # 4. merge_train
    mt_cfg = cfg.get("merge_train") if isinstance(cfg.get("merge_train"), dict) else {}
    if mt_cfg.get("enabled") is True:
        _add(
            "p2",
            "merge_train",
            "configured",
            "Merge train is enabled in .ops/fractalpus.json.",
            "merge_train.enabled=true",
            "fractalpus ship --help",
        )
    else:
        _add(
            "p1",
            "merge_train",
            "missing",
            "Merge train is not enabled in .ops/fractalpus.json for serialized PR verification.",
            "merge_train.enabled not true",
            "fractalpus init --repo .",
        )

    # 5. eval_firewall
    if "eval_firewall" in wf_blob or (cfg.get("eval_firewall") or {}).get("enabled"):
        _add(
            "p2",
            "eval_firewall",
            "configured",
            "Eval firewall is enabled for automated regression gating.",
            "eval_firewall configured",
            "fractalpus ci-local",
        )
    else:
        _add(
            "p1",
            "eval_firewall",
            "under_utilized",
            "Eval firewall is not explicitly configured in repo config or CI.",
            "not found in .ops/fractalpus.json or workflows",
            "fractalpus ci-local",
        )

    # 6. budget_ledger
    budget_ops = _resolve_ops_dir(root, filename="budget_ledger.jsonl")
    if (budget_ops / "budget_ledger.jsonl").is_file() or (cfg.get("budget_ledger") or {}).get("enabled"):
        _add(
            "p2",
            "budget_ledger",
            "configured",
            "BudgetLedger telemetry is active in .ops/.",
            ".ops/budget_ledger.jsonl or config present",
            "fractalpus metrics",
        )
    else:
        _add(
            "p2",
            "budget_ledger",
            "under_utilized",
            "No BudgetLedger file detected for cross-wave cost and token tracking.",
            ".ops/budget_ledger.jsonl absent",
            "fractalpus metrics",
        )

    # 7. polyglot_onboard
    languages = list(signals.get("languages") or [])
    if len(languages) > 1 and not signals.get("has_ops_config"):
        _add(
            "p0",
            "polyglot_onboard",
            "missing",
            f"Multi-language repo ({', '.join(languages)}) lacks .ops/fractalpus.json cartridge.",
            f"languages={','.join(languages)}",
            "fractalpus onboard --repo .",
        )
    elif not signals.get("fractalpus_cartridge"):
        _add(
            "p0",
            "polyglot_onboard",
            "missing",
            "Repository is missing core Fractalpus cartridge files (.ops/fractalpus.json and/or AGENTS.md).",
            f"has_ops_config={signals.get('has_ops_config')}, has_agents_md={signals.get('has_agents_md')}",
            "fractalpus onboard --repo .",
        )

    # 8. cross_harness_bridges
    bridge_files = [
        p
        for p in (
            root / ".codex" / "instructions.md",
            root / "CLAUDE.md",
            root / ".cursor" / "rules" / "fractalpus.mdc",
        )
        if p.is_file() and BRIDGE_START in p.read_text(encoding="utf-8", errors="ignore")
    ]
    if bridge_files:
        _add(
            "p2",
            "cross_harness_bridges",
            "configured",
            f"{len(bridge_files)} managed cross-harness bridge(s) present.",
            ", ".join(p.relative_to(root).as_posix() for p in bridge_files),
            "fractalpus discover --export-bridges --check",
        )
    else:
        _add(
            "p1",
            "cross_harness_bridges",
            "missing",
            "No managed cross-harness bridges found for Codex, Claude Code, or Cursor.",
            "no FRACTALPUS:BRIDGE markers in repo",
            "fractalpus discover --export-bridges",
        )

    # 9. cul_visual_qa
    cul_ops = _resolve_ops_dir(root, filename="cul.json")
    if (cfg.get("cul") or {}).get("enabled") or (cul_ops / "cul.json").is_file():
        _add(
            "p2",
            "cul_visual_qa",
            "configured",
            "CUL visual QA is configured for desktop/window verification.",
            "cul config present",
            "fractalpus cul status",
        )
    else:
        _add(
            "p2",
            "cul_visual_qa",
            "under_utilized",
            "CUL visual QA is not configured (optional unless verifying desktop/GUI apps).",
            "no cul config in .ops/fractalpus.json",
            "fractalpus cul status",
        )

    gaps.sort(key=lambda item: (_PRIORITY_ORDER.get(item["priority"], 99), item["primitive"]))
    return gaps


def _render_managed_block() -> str:
    return f"{BRIDGE_START}\n{_MANAGED_BRIDGE_BODY.rstrip()}\n{BRIDGE_END}"


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via same-directory temp file, fsync, and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _merge_managed_block(existing: str, *, header: str = "") -> str:
    """Insert or replace the managed bridge block while preserving user content."""
    block = _render_managed_block()
    if BRIDGE_START in existing and BRIDGE_END in existing:
        start_idx = existing.index(BRIDGE_START)
        end_marker_idx = existing.index(BRIDGE_END)
        if end_marker_idx < start_idx:
            raise ValueError(
                "Inverted bridge markers detected (BRIDGE_END before BRIDGE_START); "
                "refusing to splice file."
            )
        end_idx = end_marker_idx + len(BRIDGE_END)
        updated = existing[:start_idx] + block + existing[end_idx:]
        return updated if updated.endswith("\n") else updated + "\n"
    if existing.strip():
        sep = "\n\n" if not existing.endswith("\n\n") else ""
        return f"{existing.rstrip()}{sep}{block}\n"
    if header:
        return f"{header.rstrip()}\n\n{block}\n"
    return f"{block}\n"


def _bridge_target(repo_root: Path, harness: str) -> tuple[Path, str]:
    if harness == "codex":
        return repo_root / ".codex" / "instructions.md", "# Codex Instructions (Fractalpus Bridge)"
    if harness == "claude":
        return repo_root / "CLAUDE.md", "# CLAUDE.md (Fractalpus Bridge)"
    if harness == "cursor":
        header = (
            "---\n"
            "description: Fractalpus cross-harness org invariants\n"
            "alwaysApply: true\n"
            "---"
        )
        return repo_root / ".cursor" / "rules" / "fractalpus.mdc", header
    raise ValueError(f"Unsupported bridge harness: {harness}")


def _resolve_requested_harnesses(repo_root: Path, harnesses: list[str] | None) -> list[str]:
    if harnesses is not None:
        resolved: list[str] = []
        for raw in harnesses:
            key = _HARNESS_BRIDGE_ALIASES.get(raw.strip().lower())
            if key and key not in resolved:
                resolved.append(key)
        return resolved or ["generic"]
    probe = probe_environment(repo_root)
    detected = probe.get("detected_harnesses") or []
    auto: list[str] = []
    for name in detected:
        mapped = _HARNESS_BRIDGE_ALIASES.get(name)
        if mapped and mapped not in auto:
            auto.append(mapped)
    if "generic" not in auto:
        auto.append("generic")
    if len(auto) == 1:
        return ["codex", "claude", "cursor", "generic"]
    return auto


def export_harness_bridges(
    repo_root: Path,
    harnesses: list[str] | None = None,
    *,
    dry_run: bool = False,
    check: bool = False,
) -> dict[str, Any]:
    """Generate, preview, or drift-check managed cross-harness bridges.

    Returns a dict with ``ok``, ``exit_code``, ``actions``, ``up_to_date``,
    ``drifted``, ``missing``, and ``generic_ok``.
    """
    root = Path(repo_root).expanduser().resolve()
    targets = _resolve_requested_harnesses(root, harnesses)

    actions: list[dict[str, Any]] = []
    up_to_date: list[str] = []
    drifted: list[str] = []
    missing: list[str] = []
    generic_ok = True

    for h in targets:
        if h == "generic":
            agents_path = root / "AGENTS.md"
            present = agents_path.is_file()
            generic_ok = present
            rel = "AGENTS.md"
            if present:
                up_to_date.append(rel)
                actions.append({"harness": "generic", "path": rel, "status": "up_to_date"})
            else:
                missing.append(rel)
                actions.append({"harness": "generic", "path": rel, "status": "missing"})
            continue

        target_path, header = _bridge_target(root, h)
        rel = target_path.relative_to(root).as_posix()
        existed = target_path.is_file()
        existing_text = target_path.read_text(encoding="utf-8", errors="ignore") if existed else ""
        desired_text = _merge_managed_block(existing_text, header=header)

        if not existed:
            missing.append(rel)
            status = "create"
        elif existing_text != desired_text:
            drifted.append(rel)
            status = "update"
        else:
            up_to_date.append(rel)
            status = "up_to_date"

        if status != "up_to_date" and not dry_run and not check:
            _atomic_write_text(target_path, desired_text)
            actions.append({"harness": h, "path": rel, "status": f"written:{status}"})
        else:
            actions.append({"harness": h, "path": rel, "status": status})

    if check:
        has_drift = bool(missing or drifted)
        return {
            "ok": not has_drift,
            "exit_code": 2 if has_drift else 0,
            "mode": "check",
            "harnesses": targets,
            "generic_ok": generic_ok,
            "up_to_date": up_to_date,
            "drifted": drifted,
            "missing": missing,
            "actions": actions,
        }

    return {
        "ok": True,
        "exit_code": 0,
        "mode": "dry_run" if dry_run else "write",
        "harnesses": targets,
        "generic_ok": generic_ok,
        "up_to_date": up_to_date,
        "drifted": drifted,
        "missing": missing,
        "actions": actions,
    }


_LEDGER_STATES = (
    "available",
    "enabled",
    "discovered",
    "selected",
    "invoked",
    "executed",
    "effective",
    "verified",
)
_LEDGER_TAIL_BYTES = 262_144  # 256 KB tail-bounded read for <50ms lookup
_LEDGER_CACHE: dict[str, tuple[int, int, dict[str, int]]] = {}
_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")


def _tokenize_context(text: str) -> set[str]:
    tokens: set[str] = set()
    for raw in _TOKEN_RE.findall(text.lower()):
        tokens.add(raw)
        if "_" in raw:
            tokens.update(part for part in raw.split("_") if len(part) >= 2)
    return tokens


def _extract_context_tokens(task_context: str | dict[str, Any] | None) -> tuple[set[str], str]:
    if not task_context:
        return set(), ""
    if isinstance(task_context, str):
        return _tokenize_context(task_context), task_context.lower()
    if isinstance(task_context, dict):
        parts: list[str] = []
        for key in ("task", "goal", "description", "error", "query", "summary"):
            val = task_context.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val)
        files = task_context.get("files")
        if isinstance(files, (list, tuple)):
            for f in files:
                if isinstance(f, str) and f.strip():
                    parts.append(f.replace("/", " ").replace("\\", " ").replace(".", " "))
        elif isinstance(files, str) and files.strip():
            parts.append(files.replace("/", " ").replace("\\", " ").replace(".", " "))
        tags = task_context.get("tags")
        if isinstance(tags, (list, tuple)):
            parts.extend(str(t) for t in tags if t)
        blob = " ".join(parts)
        return _tokenize_context(blob), blob.lower()
    return set(), ""


def _read_ledger_summary_fast(ledger_path: Path) -> dict[str, int]:
    summary: dict[str, int] = {state: 0 for state in _LEDGER_STATES}
    try:
        st = ledger_path.stat()
    except OSError:
        return summary
    if not stat.S_ISREG(st.st_mode):
        return summary

    cache_key = str(ledger_path)
    cached = _LEDGER_CACHE.get(cache_key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return dict(cached[2])

    try:
        with ledger_path.open("rb") as fh:
            if st.st_size > _LEDGER_TAIL_BYTES:
                fh.seek(st.st_size - _LEDGER_TAIL_BYTES)
                fh.readline()  # discard partial first line
            raw_bytes = fh.read()
        for line in raw_bytes.decode("utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            state = rec.get("state") or rec.get("status")
            if isinstance(state, str) and state in summary:
                summary[state] += 1
    except OSError:
        return summary

    if len(_LEDGER_CACHE) >= 32:
        _LEDGER_CACHE.clear()
    _LEDGER_CACHE[cache_key] = (st.st_mtime_ns, st.st_size, dict(summary))
    return summary


def _read_head_text(path: Path, max_bytes: int = 512) -> str:
    try:
        with path.open("rb") as fh:
            return fh.read(max_bytes).decode("utf-8", errors="ignore")
    except OSError:
        return ""


def _score_capability(
    capability_id: str,
    kind: str,
    status: str,
    meta_text: str,
    ctx_tokens: set[str],
    ctx_blob: str,
) -> dict[str, Any]:
    score = 0.0
    reasons: list[str] = []
    cap_lower = capability_id.lower()
    if cap_lower in ctx_blob:
        score += 5.0
        reasons.append("exact_id_match")

    id_tokens = _tokenize_context(cap_lower)
    id_overlap = sorted(id_tokens & ctx_tokens)
    if id_overlap:
        score += 2.0 * len(id_overlap)
        reasons.append(f"id_tokens:{','.join(id_overlap[:4])}")

    meta_tokens = _tokenize_context(meta_text) - id_tokens
    meta_overlap = sorted(meta_tokens & ctx_tokens)
    if meta_overlap:
        score += 1.0 * len(meta_overlap)
        reasons.append(f"context_tokens:{','.join(meta_overlap[:4])}")

    if status in ("enabled", "available"):
        score += 0.5
    elif status in ("degraded", "disabled"):
        score -= 1.0

    return {
        "capability_id": capability_id,
        "kind": kind,
        "status": status,
        "relevance_score": round(score, 2),
        "match_reasons": reasons,
    }


def record_capability_event(
    repo_root: str | Path,
    *,
    stage: str,
    capability_id: str,
    execution_id: str,
    parent_event_id: str | None = None,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a single capability lifecycle event with 1-to-1 execution provenance.

    Validates ``stage`` against the 8 canonical states, assigns a distinct ``event_id``,
    and prevents duplicate ``invoked`` events for the same ``execution_id``.
    """
    if stage not in _LEDGER_STATES:
        raise ValueError(f"Invalid capability ledger stage: {stage!r}")
    if not capability_id or not execution_id:
        raise ValueError("capability_id and execution_id must be non-empty")

    root = Path(repo_root).expanduser().resolve()
    ledger_path = root / ".ops" / "capability_ledger.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)

    # Never emit duplicate 'invoked' events for one execution_id
    if stage == "invoked" and ledger_path.is_file():
        try:
            with ledger_path.open("rb") as fh:
                st = fh.seek(0, 2)
                if st > _LEDGER_TAIL_BYTES:
                    fh.seek(st - _LEDGER_TAIL_BYTES)
                    fh.readline()
                else:
                    fh.seek(0)
                for line in fh.read().decode("utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (
                        isinstance(rec, dict)
                        and rec.get("execution_id") == execution_id
                        and (rec.get("stage") == "invoked" or rec.get("state") == "invoked")
                    ):
                        return {
                            **rec,
                            "emitted": False,
                            "duplicate": True,
                        }
        except OSError:
            pass

    event_id = f"evt_{uuid.uuid4().hex[:16]}"
    record: dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": event_id,
        "execution_id": execution_id,
        "parent_event_id": parent_event_id,
        "capability_id": capability_id,
        "stage": stage,
        "state": stage,
        "provenance": dict(provenance) if provenance else {},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")

    _LEDGER_CACHE.pop(str(ledger_path), None)
    return {**record, "emitted": True, "duplicate": False}


def build_action_time_capability_index(
    repo_root: Path | str,
    task_context: str | dict[str, Any] | None = None,
    *,
    max_hints: int = 6,
    budget_ms: float = 50.0,
) -> dict[str, Any]:
    """Build a fast (<50ms), pure-stdlib action-time capability & SmartScript index.

    Scans ``<repo_root>/.ops/smartscripts/``, ``<repo_root>/fractalpus.config.json``,
    ``<repo_root>/.ops/fractalpus.json``, and ``<repo_root>/.ops/capability_ledger.jsonl``
    without heavy imports, secret reads, or machine-local path leakage.
    When ``task_context`` is provided, also scores and ranks skills, SmartScripts,
    roles, and tools by situational relevance.
    """
    t0 = time.perf_counter()
    root = _normalize_git_repo_root(Path(repo_root).expanduser().resolve())
    local_ops_dir = root / ".ops"
    primary_root = _resolve_primary_repo_root_safe(root)
    primary_ops_dir = (primary_root / ".ops") if primary_root is not None else None

    # 1. Scan .ops/smartscripts/ (worktree-local overrides primary)
    smartscripts: list[dict[str, Any]] = []
    smartscripts_meta: dict[str, str] = {}
    smartscripts_dir = _resolve_ops_dir(root, filename="smartscripts") / "smartscripts"
    if smartscripts_dir.is_dir():
        for entry in sorted(smartscripts_dir.iterdir(), key=lambda p: p.name):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            skill_id = entry.name
            active = _read_json_safe(entry / "active.json")
            active_version = active.get("active_version", active.get("version"))
            manifest: dict[str, Any] = {}
            if active_version is not None:
                ver_num = str(active_version).lstrip("v")
                manifest = _read_json_safe(entry / f"v{ver_num}.manifest.json")

            has_active = bool(active)
            degraded = bool(
                active.get("degraded", manifest.get("degraded", False))
                or active.get("status") == "degraded"
                or manifest.get("status") == "degraded"
            )
            enabled = bool(active.get("enabled", manifest.get("enabled", has_active)))
            status = "degraded" if degraded else ("enabled" if enabled else "disabled")
            smartscripts.append(
                {
                    "skill_id": skill_id,
                    "active_version": active_version,
                    "enabled": enabled,
                    "degraded": degraded,
                    "status": status,
                }
            )
            smartscripts_meta[skill_id] = " ".join(
                str(x)
                for x in (
                    manifest.get("workflow_name", ""),
                    manifest.get("description", ""),
                    active.get("description", ""),
                )
                if x
            )

    # 2. Scan config (fractalpus.config.json + primary .ops/fractalpus.json + local .ops/fractalpus.json)
    capabilities: dict[str, bool] = {}
    loaded_cfgs: list[dict[str, Any]] = []
    cfg_paths: list[Path] = [root / "fractalpus.config.json"]
    if primary_ops_dir is not None and primary_ops_dir != local_ops_dir:
        cfg_paths.append(primary_ops_dir / "fractalpus.json")
    resolved_cfg_path = _resolve_ops_dir(root, filename="fractalpus.json") / "fractalpus.json"
    if resolved_cfg_path not in cfg_paths:
        cfg_paths.append(resolved_cfg_path)
    local_cfg_path = local_ops_dir / "fractalpus.json"
    if local_cfg_path not in cfg_paths:
        cfg_paths.append(local_cfg_path)
    for cfg_path in cfg_paths:
        cfg = _read_json_safe(cfg_path)
        if not cfg:
            continue
        loaded_cfgs.append(cfg)
        for section_key in ("capabilities", "features"):
            section = cfg.get(section_key)
            if isinstance(section, dict):
                for k, v in section.items():
                    if isinstance(v, bool):
                        capabilities[str(k)] = v
        for k, v in cfg.items():
            if isinstance(v, bool):
                capabilities[str(k)] = v

    # 3. Summarize .ops/capability_ledger.jsonl (tail-bounded + mtime/size cached)
    ledger_ops_dir = _resolve_ops_dir(root, filename="capability_ledger.jsonl")
    ledger_summary = _read_ledger_summary_fast(ledger_ops_dir / "capability_ledger.jsonl")

    # 3b. Resolve peer_reviewers config & availability (opt-in auto-leverage)
    peer_cfg: dict[str, Any] = {}
    override_ops_dirs = [local_ops_dir]
    if primary_ops_dir is not None and primary_ops_dir != local_ops_dir:
        override_ops_dirs.append(primary_ops_dir)
    has_external_cfg_override = bool(
        os.environ.get("FRACTALPUS_CONFIG")
        or os.environ.get("FRACTALPUS_USER_CONFIG")
        or any(
            (d / fname).is_file()
            for d in override_ops_dirs
            for fname in ("fractalpus.local.json", "ORG_CONFIG.json")
        )
    )
    if has_external_cfg_override and callable(resolve_peer_reviewers_config):
        try:
            res = resolve_peer_reviewers_config(cwd=root)
            if isinstance(res, dict):
                peer_cfg = res
        except Exception:
            peer_cfg = {}
    else:
        for cfg in loaded_cfgs:
            pr = cfg.get("peer_reviewers")
            if isinstance(pr, dict):
                for k, v in pr.items():
                    if isinstance(v, dict) and isinstance(peer_cfg.get(k), dict):
                        merged = dict(peer_cfg[k])
                        merged.update(v)
                        peer_cfg[k] = merged
                    else:
                        peer_cfg[k] = v

    any_peer_enabled = bool(
        peer_cfg.get("auto_leverage_when_enabled", False)
        and any(
            isinstance(peer_cfg.get(provider), dict) and bool(peer_cfg[provider].get("enabled"))
            for provider in ("claude_code", "codex")
        )
    )
    peer_detected: dict[str, Any] = {}
    if any_peer_enabled and callable(detect_peer_reviewers):
        try:
            det = detect_peer_reviewers(cwd=root)
            if isinstance(det, dict):
                peer_detected = det
        except Exception:
            peer_detected = {}

    active_peer_reviewers: list[str] = []
    if peer_cfg.get("auto_leverage_when_enabled", False):
        for provider in ("claude_code", "codex"):
            p_cfg = peer_cfg.get(provider)
            p_det = peer_detected.get(provider)
            is_enabled = isinstance(p_cfg, dict) and bool(p_cfg.get("enabled"))
            is_available = isinstance(p_det, dict) and bool(
                p_det.get("available") or p_det.get("binary_available")
            )
            if is_enabled and is_available:
                active_peer_reviewers.append(provider)

    ledger_events_emitted = 0
    if active_peer_reviewers:
        exec_id = f"capidx_{uuid.uuid4().hex[:12]}"
        for provider in active_peer_reviewers:
            try:
                evt = record_capability_event(
                    root,
                    stage="discovered",
                    capability_id=f"peer_reviewer:{provider}",
                    execution_id=exec_id,
                    provenance={
                        "provider": provider,
                        "auto_leverage_when_enabled": True,
                        "source": "build_action_time_capability_index",
                    },
                )
                if evt.get("emitted"):
                    ledger_events_emitted += 1
            except OSError:
                pass

    # 4. Situational relevance ranking when task_context is provided
    ranked_capabilities: list[dict[str, Any]] = []
    ctx_tokens, ctx_blob = _extract_context_tokens(task_context)
    if ctx_tokens:
        candidates: list[dict[str, Any]] = []
        for s in smartscripts:
            sid = s["skill_id"]
            candidates.append(
                _score_capability(
                    sid, "smartscript", s["status"], smartscripts_meta.get(sid, ""), ctx_tokens, ctx_blob
                )
            )
        for cap_name, cap_val in capabilities.items():
            candidates.append(
                _score_capability(
                    cap_name,
                    "tool",
                    "enabled" if cap_val else "disabled",
                    cap_name,
                    ctx_tokens,
                    ctx_blob,
                )
            )
        skills_dir = root / ".agents" / "skills"
        if skills_dir.is_dir():
            for entry in skills_dir.iterdir():
                if (time.perf_counter() - t0) * 1000.0 > budget_ms * 0.8:
                    break
                if entry.is_dir() and not entry.name.startswith("."):
                    head = _read_head_text(entry / "SKILL.md")
                    candidates.append(
                        _score_capability(entry.name, "skill", "available", head, ctx_tokens, ctx_blob)
                    )
        ops_roles_dir = _resolve_ops_dir(root, filename="roles") / "roles"
        for roles_dir in (root / "pcp" / "roles", ops_roles_dir):
            if roles_dir.is_dir():
                for entry in roles_dir.iterdir():
                    if (time.perf_counter() - t0) * 1000.0 > budget_ms * 0.85:
                        break
                    if entry.is_file() and entry.suffix in {".md", ".json", ".yaml", ".yml"}:
                        head = _read_head_text(entry)
                        candidates.append(
                            _score_capability(entry.stem, "role", "available", head, ctx_tokens, ctx_blob)
                        )
        ranked_capabilities = sorted(
            candidates,
            key=lambda item: (-item["relevance_score"], item["capability_id"]),
        )

    # 5. Build structured hints (capped at max_hints) & compact prompt_block (<= 600 chars)
    hints: list[dict[str, Any]] = []
    for provider in active_peer_reviewers:
        if len(hints) >= max_hints:
            break
        hints.append(
            {
                "id": f"peer_reviewer:{provider}",
                "kind": "peer_reviewer",
                "title": f"Peer Reviewer ({provider})",
                "invoke_hint": f"peer_reviewer:{provider} (arch/PR/security/forensics)",
                "relevance": 10.0,
                "status": "enabled",
            }
        )
    if ranked_capabilities:
        for item in ranked_capabilities[: max(0, max_hints)]:
            kind = item["kind"]
            cid = item["capability_id"]
            invoke_hint = (
                f"smartscript:{cid}"
                if kind == "smartscript"
                else (f"skill:{cid}" if kind == "skill" else cid)
            )
            hints.append(
                {
                    "id": cid,
                    "kind": kind,
                    "title": cid,
                    "invoke_hint": invoke_hint,
                    "relevance": float(item["relevance_score"]),
                    "status": "enabled" if item["status"] == "enabled" else "available",
                }
            )
    else:
        for s in smartscripts:
            if len(hints) >= max_hints:
                break
            if s["enabled"] and not s["degraded"]:
                hints.append(
                    {
                        "id": s["skill_id"],
                        "kind": "smartscript",
                        "title": s["skill_id"],
                        "invoke_hint": f"smartscript:{s['skill_id']}",
                        "relevance": 1.0,
                        "status": "enabled",
                    }
                )
        for cap_name in sorted(k for k, v in capabilities.items() if v):
            if len(hints) >= max_hints:
                break
            hints.append(
                {
                    "id": cap_name,
                    "kind": "tool",
                    "title": cap_name,
                    "invoke_hint": cap_name,
                    "relevance": 0.5,
                    "status": "enabled",
                }
            )

    if hints:
        lines = ["[Capabilities]"]
        for h in hints:
            lines.append(f"- {h['kind']}:{h['id']} ({h['status']}) -> {h['invoke_hint']}")
        prompt_block = "\n".join(lines)[:600]
    else:
        prompt_block = ""

    # 6. Build compact decision-boundary hints
    decision_hints: list[str] = []
    enabled_scripts = [s["skill_id"] for s in smartscripts if s["enabled"] and not s["degraded"]]
    degraded_scripts = [s["skill_id"] for s in smartscripts if s["degraded"]]
    if enabled_scripts:
        decision_hints.append(
            f"SmartScripts active ({len(enabled_scripts)}): {', '.join(enabled_scripts[:5])}"
        )
    if degraded_scripts:
        decision_hints.append(
            f"Degraded SmartScripts ({len(degraded_scripts)}): {', '.join(degraded_scripts[:5])}"
        )
    enabled_caps = sorted(k for k, v in capabilities.items() if v)
    if enabled_caps:
        decision_hints.append(f"Enabled capabilities: {', '.join(enabled_caps[:6])}")
    if any(ledger_summary.values()):
        decision_hints.append(
            "Capability ledger: "
            f"available={ledger_summary['available']}, "
            f"enabled={ledger_summary['enabled']}, "
            f"invoked={ledger_summary['invoked']}, "
            f"effective={ledger_summary['effective']}"
        )
    if active_peer_reviewers:
        decision_hints.append(
            f"Peer reviewers ({', '.join(active_peer_reviewers)}) enabled & available: "
            "leverage at architectural planning, PR review, security/concurrency verification, "
            "and root-cause forensics decision boundaries."
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "schema_version": "1.0",
        "elapsed_ms": elapsed_ms,
        "hints": hints,
        "prompt_block": prompt_block,
        "ledger_events_emitted": ledger_events_emitted,
        "smartscripts": smartscripts,
        "capabilities": capabilities,
        "decision_hints": decision_hints,
        "ledger_summary": ledger_summary,
        "ranked_capabilities": ranked_capabilities,
        "relevant_capabilities": ranked_capabilities,
    }
