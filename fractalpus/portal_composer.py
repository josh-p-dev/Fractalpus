"""Think With Portals: live organ graph, dormancy detector, combo synthesizer & skill reflex engine.

Pure Python 3.10+ stdlib module with zero third-party dependencies, zero
``sys.path`` mutations, zero bare ``scripts`` imports, and zero subprocess
spawns during discovery. Works identically inside Fractalpus and in any clean
external downstream repository under ``PYTHONPATH=""``.

Privacy & honesty guarantees:
- Never reads ``.env`` files or secret key file contents (presence check only).
- Sanitizes all emitted paths to symbolic labels (``<repo>``, ``<localappdata>``,
  ``<user-home>``, ``<external-bin>``) so machine-local usernames never leak.
- Distinguishes structural facts (programs) from semantic ranking/synthesis
  (pluggable ``evaluator`` callable or opt-in hosted ``jev-1.16.0`` adapter).
"""

from __future__ import annotations

import argparse
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time
from typing import Any, Callable, Mapping, Sequence

# ---------------------------------------------------------------------------
# Public constants (frozen contract)
# ---------------------------------------------------------------------------

SCHEMA_VERSION: str = "fractalpus.portal_composer.v1"
DEFAULT_STALE_HOURS: float = 72.0
DEFAULT_REFLEX_CAPSULE_MAX_CHARS: int = 1800

ORGAN_STATUSES: tuple[str, ...] = (
    "actuated",
    "available_unexercised",
    "telemetry_only",
    "dormant",
    "unavailable",
)


def _normalize_limit(limit: int | None) -> int | None:
    """Return a positive integer cap, or ``None`` for unbounded."""
    if limit is None or isinstance(limit, bool):
        return None
    val = int(limit)
    return max(1, val) if val > 0 else None


def _apply_limit(items: Sequence[Any], limit: int | None) -> list[Any]:
    """Slice ``items`` to ``limit`` when positive, else return all items."""
    cap = _normalize_limit(limit)
    return list(items) if cap is None else list(items[:cap])


def _load_auto_composer() -> Any | None:
    """Lazily import ``fractalpus.smartscripts.auto_composer`` (fail-open)."""
    try:
        import importlib

        return importlib.import_module("fractalpus.smartscripts.auto_composer")
    except Exception:
        return None


def _discover_auto_composer_catalog(repo_root: str | Path | None = None) -> list[Any]:
    """Discover portal nodes via ``auto_composer`` when available (fail-open)."""
    ac = _load_auto_composer()
    if ac is None:
        return []
    discover_fn = getattr(ac, "discover_portal_catalog", None)
    if not callable(discover_fn):
        return []
    try:
        return list(discover_fn(repo_root))
    except Exception:
        return []


def _known_organ_ids(
    graph_dict: Mapping[str, Any] | None = None,
    *,
    repo_root: str | Path | None = None,
) -> set[str]:
    """Dynamically derive valid organ/portal IDs from the live graph and catalog."""
    ids: set[str] = set()
    if isinstance(graph_dict, Mapping):
        organs_map = graph_dict.get("organs")
        if isinstance(organs_map, Mapping):
            ids.update(str(k) for k in organs_map.keys() if str(k).strip())
    if not ids or repo_root is not None:
        for node in _discover_auto_composer_catalog(repo_root):
            nid = str(getattr(node, "id", "") or "").strip()
            if nid:
                ids.add(nid)
    return ids


def compose_with_auto_composer(
    goal: str,
    repo_root: str | Path = ".",
    *,
    llm_fn: Callable[[str, list[dict[str, Any]]], Any] | None = None,
    jev_fn: Callable[[dict[str, Any], str], Any] | None = None,
    visited_stack: Sequence[str] | None = None,
    composition_id: str | None = None,
    top_k: int = 12,
    source_tokens_est: int | None = None,
) -> dict[str, Any] | None:
    """Delegate recursive portal DAG composition to ``auto_composer`` (fail-open)."""
    ac = _load_auto_composer()
    if ac is None:
        return None
    discover_fn = getattr(ac, "discover_portal_catalog", None)
    compose_fn = getattr(ac, "compose_portal_plan", None)
    if not callable(discover_fn) or not callable(compose_fn):
        return None
    try:
        catalog = discover_fn(repo_root)
        plan = compose_fn(
            goal,
            catalog,
            llm_fn=llm_fn,
            jev_fn=jev_fn,
            visited_stack=visited_stack,
            composition_id=composition_id,
            top_k=top_k,
            source_tokens_est=source_tokens_est,
        )
        return plan.to_dict() if hasattr(plan, "to_dict") else dict(plan)
    except Exception:
        return None

_MAX_JSONL_TAIL_BYTES: int = 256 * 1024  # 256 KiB bounded tail reads
_MAX_SHIFT_CARDS_SCAN: int = 64
_MAX_WAVE_PLANS_SCAN: int = 64
_MAX_CACHE_ENTRIES: int = 16
_SEVERITY_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2}
_TOPOLOGY_CAP_KEYS: tuple[str, ...] = (
    "max_parallel_l1",
    "max_parallel_l2_per_l1",
    "max_parallel_l3_per_l2",
    "max_workers_per_l2",
    "max_subagents_per_l3",
)
_LEGACY_RULE_CANDIDATES: tuple[str, ...] = (
    "CLAUDE.md",
    ".cursorrules",
    ".windsurfrules",
    ".clinerules",
    ".github/copilot-instructions.md",
)
_BROWSER_TOKENS: tuple[str, ...] = (
    "playwright",
    "browser",
    "cdp",
    "web_swarm",
    "chromium",
    "chrome",
    "firefox",
    "edge",
)
_DESKTOP_TOKENS: tuple[str, ...] = (
    "cul_cli",
    "culd",
    "native_bridge",
    "desktop",
    "hdesk",
    "win32",
    "dxgi",
    "ghost_hands",
)

# Regexes for redacting machine-local user profile and external binary paths.
_RE_WIN_LOCALAPPDATA = re.compile(
    r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"';,]+[\\/]+AppData[\\/]+Local",
    re.IGNORECASE,
)
_RE_WIN_APPDATA = re.compile(
    r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"';,]+[\\/]+AppData[\\/]+Roaming",
    re.IGNORECASE,
)
_RE_WIN_USER_PROFILE = re.compile(
    r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s\"';,]+",
    re.IGNORECASE,
)
_RE_MAC_USER_HOME = re.compile(r"/Users/[^/\s\"';,]+")
_RE_LINUX_USER_HOME = re.compile(r"/home/[^/\s\"';,]+")
_RE_WIN_PROG_FILES = re.compile(
    r"[A-Za-z]:[\\/]+Program Files(?: \(x86\))?[\\/]+[^\s\"';,]+",
    re.IGNORECASE,
)
_RE_POSIX_EXT_BIN = re.compile(
    r"/(?:usr/local/bin|opt/homebrew/bin|usr/bin)/[^\s\"';,]+"
)

# Thread-safe mtime-keyed structural cache for < 15ms warm reflex assembly.
_CACHE_LOCK = threading.Lock()
_STRUCTURAL_REFLEX_CACHE: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()

# ---------------------------------------------------------------------------
# Path sanitization & safe IO helpers
# ---------------------------------------------------------------------------


def _normalize_sep(text: str) -> str:
    return text.replace("\\", "/")


def _replace_prefix_ci(text: str, prefix: str, replacement: str) -> str:
    if not prefix:
        return text
    norm_text = _normalize_sep(text)
    norm_prefix = _normalize_sep(prefix).rstrip("/")
    if not norm_prefix or norm_prefix in {".", "/"}:
        return norm_text
    pattern = re.compile(re.escape(norm_prefix), re.IGNORECASE)
    return pattern.sub(replacement, norm_text)


def _sanitize_path_text(
    text: str,
    *,
    repo_root: Path | None = None,
    ops_dir: Path | None = None,
) -> str:
    """Replace machine-local paths and usernames with symbolic labels."""
    if not text:
        return ""
    out = _normalize_sep(str(text))

    # Replace explicit repo/ops prefixes first so they map to <repo>/.ops or <repo>.
    if ops_dir is not None and repo_root is not None:
        try:
            rel_ops = ops_dir.resolve().relative_to(repo_root.resolve())
            ops_label = f"<repo>/{rel_ops.as_posix()}" if rel_ops.parts else "<repo>"
        except ValueError:
            ops_label = "<ops>"
        out = _replace_prefix_ci(out, str(ops_dir.resolve()), ops_label)
        out = _replace_prefix_ci(out, str(ops_dir), ops_label)
    elif ops_dir is not None:
        out = _replace_prefix_ci(out, str(ops_dir.resolve()), "<ops>")
        out = _replace_prefix_ci(out, str(ops_dir), "<ops>")

    if repo_root is not None:
        out = _replace_prefix_ci(out, str(repo_root.resolve()), "<repo>")
        out = _replace_prefix_ci(out, str(repo_root), "<repo>")

    # Replace well-known user environment directories.
    env_pairs = (
        ("LOCALAPPDATA", "<localappdata>"),
        ("APPDATA", "<appdata>"),
        ("USERPROFILE", "<user-home>"),
        ("HOME", "<user-home>"),
    )
    for env_name, label in env_pairs:
        val = os.environ.get(env_name, "").strip()
        if val and len(val) >= 3:
            out = _replace_prefix_ci(out, val, label)

    # Generic fallback patterns for paths captured from probe files or logs.
    out = _RE_WIN_LOCALAPPDATA.sub("<localappdata>", out)
    out = _RE_WIN_APPDATA.sub("<appdata>", out)
    out = _RE_WIN_USER_PROFILE.sub("<user-home>", out)
    out = _RE_MAC_USER_HOME.sub("<user-home>", out)
    out = _RE_LINUX_USER_HOME.sub("<user-home>", out)
    out = _RE_WIN_PROG_FILES.sub(
        lambda m: f"<external-bin>/{Path(_normalize_sep(m.group(0))).name}", out
    )
    out = _RE_POSIX_EXT_BIN.sub(
        lambda m: f"<external-bin>/{Path(m.group(0)).name}", out
    )
    return out


def _sanitize_value(
    value: Any,
    *,
    repo_root: Path | None = None,
    ops_dir: Path | None = None,
) -> Any:
    """Recursively sanitize strings inside mappings, lists, and tuples."""
    if isinstance(value, str):
        return _sanitize_path_text(value, repo_root=repo_root, ops_dir=ops_dir)
    if isinstance(value, Path):
        return _sanitize_path_text(str(value), repo_root=repo_root, ops_dir=ops_dir)
    if isinstance(value, Mapping):
        return {
            str(k): _sanitize_value(v, repo_root=repo_root, ops_dir=ops_dir)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_value(item, repo_root=repo_root, ops_dir=ops_dir) for item in value]
    if isinstance(value, tuple):
        return [_sanitize_value(item, repo_root=repo_root, ops_dir=ops_dir) for item in value]
    return value


def _parse_iso_utc(raw: Any) -> datetime | None:
    """Parse ISO-8601 timestamp safely on Python 3.10+ (normalizing trailing Z)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z") or text.endswith("z"):
        text = f"{text[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _compute_age_hours(latest: datetime | None, now_utc: datetime) -> float | None:
    if latest is None:
        return None
    delta_s = (now_utc.astimezone(timezone.utc) - latest.astimezone(timezone.utc)).total_seconds()
    if delta_s < 0:
        return 0.0
    return round(delta_s / 3600.0, 2)


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _read_jsonl_tail(
    path: Path,
    *,
    max_bytes: int = _MAX_JSONL_TAIL_BYTES,
) -> tuple[list[dict[str, Any]], bool]:
    """Read up to ``max_bytes`` from the tail of a JSONL file as dict rows."""
    try:
        if not path.is_file():
            return [], False
        size = path.stat().st_size
        if size <= 0:
            return [], False
        truncated = size > max_bytes
        with path.open("rb") as fh:
            if truncated:
                fh.seek(size - max_bytes)
                raw = fh.read()
                # Drop partial first line when seeking mid-file.
                nl_idx = raw.find(b"\n")
                if nl_idx != -1:
                    raw = raw[nl_idx + 1 :]
            else:
                raw = fh.read()
        rows: list[dict[str, Any]] = []
        for line in raw.decode("utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
        return rows, truncated
    except Exception:
        return [], False


def _count_jsonl_nonempty_tail(
    path: Path,
    *,
    max_bytes: int = _MAX_JSONL_TAIL_BYTES,
) -> tuple[int, bool]:
    try:
        if not path.is_file():
            return 0, False
        size = path.stat().st_size
        if size <= 0:
            return 0, False
        truncated = size > max_bytes
        with path.open("rb") as fh:
            if truncated:
                fh.seek(size - max_bytes)
                raw = fh.read()
                nl_idx = raw.find(b"\n")
                if nl_idx != -1:
                    raw = raw[nl_idx + 1 :]
            else:
                raw = fh.read()
        count = sum(1 for ln in raw.splitlines() if ln.strip())
        return count, truncated
    except Exception:
        return 0, False


def _safe_mtime_ns(path: Path) -> int:
    try:
        return int(path.stat().st_mtime_ns)
    except OSError:
        return 0


def _module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except Exception:
        return False


def _resolve_ops_dir(repo_root: Path, ops_dir: str | Path | None) -> Path:
    if ops_dir is not None:
        p = Path(ops_dir)
        return p if p.is_absolute() else (repo_root / p)
    return repo_root / ".ops"


def _resolve_timestamp_from_row(row: Mapping[str, Any]) -> datetime | None:
    for key in (
        "timestamp_utc",
        "ts_utc",
        "recorded_utc",
        "created_utc",
        "updated_utc",
        "probed_utc",
    ):
        dt = _parse_iso_utc(row.get(key))
        if dt is not None:
            return dt
    return None


def _max_dt(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if a >= b else b


# ---------------------------------------------------------------------------
# Frozen dataclasses (frozen contract)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RepoProfileFacts:
    repo_name: str
    is_fractalpus_self: bool
    stacks: tuple[str, ...]
    legacy_rule_files: tuple[str, ...]
    has_ops_dir: bool
    has_active_mission: bool
    has_git_dir: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_name": self.repo_name,
            "is_fractalpus_self": self.is_fractalpus_self,
            "stacks": list(self.stacks),
            "legacy_rule_files": list(self.legacy_rule_files),
            "has_ops_dir": self.has_ops_dir,
            "has_active_mission": self.has_active_mission,
            "has_git_dir": self.has_git_dir,
        }


@dataclass(frozen=True)
class OrganNode:
    organ_id: str
    display_name: str
    category: str
    status: str
    available: bool
    actuated: bool
    receipt_count: int
    latest_receipt_utc: str | None
    receipt_age_hours: float | None
    cost_usd_est: float | None
    evidence: dict[str, Any]
    activation_command: str
    evidence_class: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "display_name": self.display_name,
            "category": self.category,
            "status": self.status,
            "available": self.available,
            "actuated": self.actuated,
            "receipt_count": self.receipt_count,
            "latest_receipt_utc": self.latest_receipt_utc,
            "receipt_age_hours": self.receipt_age_hours,
            "cost_usd_est": self.cost_usd_est,
            "evidence": _sanitize_value(self.evidence),
            "activation_command": _sanitize_path_text(self.activation_command),
            "evidence_class": self.evidence_class,
        }


@dataclass(frozen=True)
class OrganGraph:
    schema_version: str
    generated_utc: str
    repo_name: str
    repo_profile: RepoProfileFacts
    organs: dict[str, OrganNode]
    summary: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_utc": self.generated_utc,
            "repo_name": self.repo_name,
            "repo_profile": self.repo_profile.to_dict(),
            "organs": {oid: node.to_dict() for oid, node in self.organs.items()},
            "summary": _sanitize_value(self.summary),
        }


@dataclass(frozen=True)
class DormancyFinding:
    code: str
    severity: str
    organ_id: str
    title: str
    detail: str
    evidence: dict[str, Any]
    activation_command: str
    unlocks_portal_combos: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "organ_id": self.organ_id,
            "title": self.title,
            "detail": _sanitize_path_text(self.detail),
            "evidence": _sanitize_value(self.evidence),
            "activation_command": _sanitize_path_text(self.activation_command),
            "unlocks_portal_combos": list(self.unlocks_portal_combos),
        }


@dataclass(frozen=True)
class PortalCombo:
    combo_id: str
    title: str
    organs: tuple[str, ...]
    live_organs: tuple[str, ...]
    actuated_organs: tuple[str, ...]
    missing_organs: tuple[str, ...]
    readiness: str
    synergy_score: float
    trajectory: str
    domain_fit: tuple[str, ...]
    why_impossible_alone: str
    first_action_command: str
    activation_steps: tuple[str, ...]
    source: str
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "combo_id": self.combo_id,
            "title": self.title,
            "organs": list(self.organs),
            "live_organs": list(self.live_organs),
            "actuated_organs": list(self.actuated_organs),
            "missing_organs": list(self.missing_organs),
            "readiness": self.readiness,
            "synergy_score": round(float(self.synergy_score), 4),
            "trajectory": _sanitize_path_text(self.trajectory),
            "domain_fit": list(self.domain_fit),
            "why_impossible_alone": _sanitize_path_text(self.why_impossible_alone),
            "first_action_command": _sanitize_path_text(self.first_action_command),
            "activation_steps": [_sanitize_path_text(s) for s in self.activation_steps],
            "source": self.source,
            "rationale": _sanitize_path_text(self.rationale),
        }


@dataclass(frozen=True)
class SkillReflexEntry:
    skill_id: str
    trigger_reason: str
    priority: int
    micro_instruction: str
    backing_organs: tuple[str, ...]
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "trigger_reason": _sanitize_path_text(self.trigger_reason),
            "priority": int(self.priority),
            "micro_instruction": _sanitize_path_text(self.micro_instruction),
            "backing_organs": list(self.backing_organs),
            "source": self.source,
        }


@dataclass(frozen=True)
class SquadRecommendation:
    squad_id: str
    name: str
    origin: str
    domain: str
    roles: tuple[str, ...]
    overlay_ids: tuple[str, ...]
    rationale: str
    activation_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "squad_id": self.squad_id,
            "name": self.name,
            "origin": self.origin,
            "domain": self.domain,
            "roles": list(self.roles),
            "overlay_ids": list(self.overlay_ids),
            "rationale": _sanitize_path_text(self.rationale),
            "activation_hint": _sanitize_path_text(self.activation_hint),
        }


@dataclass(frozen=True)
class AutonomicReflexCapsule:
    schema_version: str
    generated_utc: str
    repo_name: str
    latency_ms: float
    evaluator_used: str
    active_skills: tuple[SkillReflexEntry, ...]
    portal_combos: tuple[PortalCombo, ...]
    dormancy_alerts: tuple[DormancyFinding, ...]
    recommended_squad: SquadRecommendation | None
    persisted_squads_count: int
    active_overlays_count: int
    hook_injection_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_utc": self.generated_utc,
            "repo_name": self.repo_name,
            "latency_ms": round(float(self.latency_ms), 3),
            "evaluator_used": self.evaluator_used,
            "active_skills": [s.to_dict() for s in self.active_skills],
            "portal_combos": [c.to_dict() for c in self.portal_combos],
            "dormancy_alerts": [d.to_dict() for d in self.dormancy_alerts],
            "recommended_squad": (
                self.recommended_squad.to_dict()
                if self.recommended_squad is not None
                else None
            ),
            "persisted_squads_count": int(self.persisted_squads_count),
            "active_overlays_count": int(self.active_overlays_count),
            "hook_injection_text": _sanitize_path_text(self.hook_injection_text),
        }


# ---------------------------------------------------------------------------
# Repo profiling (pure structural facts)
# ---------------------------------------------------------------------------


def _safe_list_names(directory: Path, *, limit: int = 128) -> set[str]:
    names: set[str] = set()
    try:
        if not directory.is_dir():
            return names
        with os.scandir(directory) as it:
            for idx, entry in enumerate(it):
                if idx >= limit:
                    break
                names.add(entry.name.lower())
    except OSError:
        return names
    return names


def _detect_repo_profile(repo_root: Path, ops_dir: Path) -> RepoProfileFacts:
    top_names = _safe_list_names(repo_root)
    stacks: list[str] = []

    has_pyproject = "pyproject.toml" in top_names
    has_python = (
        has_pyproject
        or "setup.py" in top_names
        or "requirements.txt" in top_names
        or any(n.endswith(".py") for n in top_names)
    )
    if has_python:
        stacks.append("python")

    has_rust = "cargo.toml" in top_names or (repo_root / "rust" / "cul" / "Cargo.toml").is_file()
    if has_rust:
        stacks.append("rust")

    pkg_json_data = _read_json_safe(repo_root / "package.json") if "package.json" in top_names else None
    has_node_ts = (
        pkg_json_data is not None
        or "tsconfig.json" in top_names
        or "pnpm-lock.yaml" in top_names
        or "bun.lockb" in top_names
    )
    if has_node_ts:
        stacks.append("node_ts")

    web_markers = {"index.html", "vite.config.ts", "vite.config.js", "next.config.js", "next.config.mjs", "next.config.ts", "svelte.config.js"}
    has_web_ui = bool(top_names & web_markers)
    if not has_web_ui and pkg_json_data is not None:
        deps: dict[str, Any] = {}
        for section in ("dependencies", "devDependencies"):
            sec = pkg_json_data.get(section)
            if isinstance(sec, dict):
                deps.update(sec)
        if any(k in deps for k in ("react", "vue", "svelte", "next", "vite", "astro", "solid-js")):
            has_web_ui = True
    if has_web_ui:
        stacks.append("web_ui")

    media_markers = {"ffmpeg.yaml", "remotion.config.ts", "remotion.config.js"}
    has_media = bool(top_names & media_markers)
    if not has_media and pkg_json_data is not None:
        all_deps = {
            **dict(pkg_json_data.get("dependencies") or {}),
            **dict(pkg_json_data.get("devDependencies") or {}),
        }
        if any(k in all_deps for k in ("remotion", "@remotion/core", "fluent-ffmpeg")):
            has_media = True
    if not has_media:
        for ext_dir in (repo_root / "assets", repo_root / "media", repo_root / "videos"):
            if ext_dir.is_dir():
                sub = _safe_list_names(ext_dir, limit=64)
                if any(n.endswith((".mp4", ".mov", ".webm", ".mkv", ".wav", ".aep", ".prproj")) for n in sub):
                    has_media = True
                    break
    if has_media:
        stacks.append("media_video")

    game_markers = {"project.godot", "unitypackage", "assets.meta"}
    has_game = bool(top_names & game_markers) or any(
        n.endswith((".uproject", ".godot", ".unity")) for n in top_names
    )
    if not has_game and (repo_root / "Assets").is_dir() and (repo_root / "ProjectSettings").is_dir():
        has_game = True
    if has_game:
        stacks.append("game_graphics")

    if "go.mod" in top_names:
        stacks.append("go")

    ml_markers = {"notebooks", "models", "datasets", "train.py", "evaluate.py"}
    has_ml = bool(top_names & ml_markers)
    if not has_ml and has_pyproject:
        try:
            text = (repo_root / "pyproject.toml").read_text(encoding="utf-8", errors="replace")[:16384].lower()
            if any(tok in text for tok in ("torch", "tensorflow", "scikit-learn", "transformers", "jax", "pandas")):
                has_ml = True
        except OSError:
            pass
    if has_ml:
        stacks.append("ml_data")

    legacy_found: list[str] = []
    for rel_path in _LEGACY_RULE_CANDIDATES:
        if (repo_root / rel_path).is_file():
            legacy_found.append(rel_path)

    is_self = (repo_root / "fractalpus" / "portal_composer.py").is_file() or (
        (repo_root / "fractalpus").is_dir() and (repo_root / "fractalpus.config.json").is_file()
    )
    has_ops_dir = ops_dir.is_dir()
    has_active_mission = (ops_dir / "MISSION.json").is_file()
    has_git_dir = (repo_root / ".git").exists()

    return RepoProfileFacts(
        repo_name=repo_root.name or str(repo_root),
        is_fractalpus_self=is_self,
        stacks=tuple(stacks),
        legacy_rule_files=tuple(legacy_found),
        has_ops_dir=has_ops_dir,
        has_active_mission=has_active_mission,
        has_git_dir=has_git_dir,
    )


# ---------------------------------------------------------------------------
# Built-in Portal Combos catalog (10 multi-organ synergies)
# ---------------------------------------------------------------------------

_BUILTIN_COMBO_SPECS: tuple[dict[str, Any], ...] = (
    {
        "combo_id": "ghost_hands_live_qa_loop",
        "title": "Ghost Hands Full-Stack Live QA Loop",
        "organs": (
            "ghost_hands_desktop",
            "ghost_hands_browser",
            "emergent_specialization",
            "patch_tournament",
        ),
        "domain_fit": ("web_ui", "node_ts", "game_graphics", "media_video", "python", "rust"),
        "trajectory": "Actuate real desktop + browser surfaces, score specialist QA overlays, and tournament-select the cleanest fix.",
        "why_impossible_alone": "DOM checks miss native GPU/OS rendering, single-agent patches skip competing hypotheses, and telemetry without live overlays cannot steer specialist QA roles.",
        "first_action_command": "fractalpus hands status",
        "activation_steps": (
            "Confirm cul_cli/culd and browser binaries via ghost_hands_probe.json.",
            "Promote verified QA overlays into .ops/specialization/overlays.jsonl.",
            "Run competing UI fixes through patch_tournament before merge.",
        ),
        "keywords": ("ui", "frontend", "browser", "desktop", "gui", "visual", "qa", "e2e", "render", "app"),
    },
    {
        "combo_id": "smartscripts_sleep_flywheel",
        "title": "SmartScripts Sleep-Compiled Reflex Flywheel",
        "organs": (
            "smartscripts_cerebellum",
            "sleep_consolidation",
            "emergent_specialization",
        ),
        "domain_fit": ("python", "rust", "node_ts", "go", "ml_data"),
        "trajectory": "Mine repeated tool traces during sleep consolidation, compile deterministic SmartScripts, and bind them to specialist overlays.",
        "why_impossible_alone": "Uncompiled traces burn LLM tokens forever, sleep consolidation without SmartScripts only summarizes prose, and overlays without scripts lack deterministic execution.",
        "first_action_command": "fractalpus smartscripts mine",
        "activation_steps": (
            "Review repeated cognitive traces in <repo>/.ops/cognitive_traces.jsonl.",
            "Compile high-frequency sequences into <repo>/.ops/smartscripts/<skill_id>/.",
            "Schedule sleep consolidation to attach script hints to active overlays.",
        ),
        "keywords": ("automate", "script", "workflow", "repeat", "trace", "ci", "verify", "sleep", "consolidate", "speed"),
    },
    {
        "combo_id": "brownfield_exorcist_wave_swarm",
        "title": "Brownfield Exorcist Parallel Wave Swarm",
        "organs": (
            "brownfield_exorcist",
            "repograph_wave_planner",
            "unlimited_parallel_bus",
        ),
        "domain_fit": ("python", "rust", "node_ts", "go", "web_ui", "ml_data"),
        "trajectory": "Strip stale legacy rule files, partition the real repo graph into disjoint contracts, and dispatch an uncapped parallel wave.",
        "why_impossible_alone": "Legacy rules poison parallel agents with contradictory instructions, while uncapped dispatch without RepoGraph contracts causes merge collisions.",
        "first_action_command": "fractalpus status",
        "activation_steps": (
            "Audit detected legacy rule files and migrate invariants to AGENTS.md.",
            "Generate disjoint ownership slices with repograph_wave_planner.",
            "Clear integer topology caps in <repo>/.ops/fractalpus.json before launch.",
        ),
        "keywords": ("onboard", "migrate", "brownfield", "legacy", "claude", "cursor", "wave", "parallel", "repo", "cleanup"),
    },
    {
        "combo_id": "tournament_jev_repograph",
        "title": "RepoGraph Patch Tournament + Hosted Jev Adjudicator",
        "organs": (
            "patch_tournament",
            "hosted_jev",
            "repograph_wave_planner",
        ),
        "domain_fit": ("python", "rust", "go", "node_ts", "ml_data"),
        "trajectory": "Target high-blast-radius modules from RepoGraph, spawn competing patch candidates, and adjudicate trade-offs with hosted jev-1.16.0.",
        "why_impossible_alone": "Single-shot edits on complex graph hubs hide regressions, while tests alone cannot weigh architectural cleanliness against minimal diff surface.",
        "first_action_command": "fractalpus jev probe",
        "activation_steps": (
            "Verify hosted jev-1.16.0 key pointer (env or fractalpus.local.json).",
            "Identify hub modules with repograph_wave_planner.",
            "Score competing patches with honest cost_usd_est receipts.",
        ),
        "keywords": ("refactor", "bug", "architecture", "tournament", "jev", "judge", "score", "compete", "hub", "risk"),
    },
    {
        "combo_id": "living_docs_sleep_atlas",
        "title": "Living Docs + RepoGraph Sleep Atlas",
        "organs": (
            "living_docs_sync",
            "repograph_wave_planner",
            "sleep_consolidation",
        ),
        "domain_fit": ("python", "rust", "node_ts", "go", "web_ui"),
        "trajectory": "Consolidate merged wave outcomes into fresh architecture maps and automatically resync living documentation manifests.",
        "why_impossible_alone": "Static docs rot after a single wave; RepoGraph captures code structure without narrative rationale; sleep consolidation captures lessons without publishing them.",
        "first_action_command": "fractalpus doctor",
        "activation_steps": (
            "Ensure living docs manifest tracks README and architecture docs.",
            "Feed RepoGraph summaries into sleep_consolidation rollups.",
            "Verify doc drift checks before opening release PRs.",
        ),
        "keywords": ("docs", "readme", "manifest", "release", "roadmap", "sync", "atlas", "knowledge", "diagram"),
    },
    {
        "combo_id": "desktop_smartscripts_autorepair",
        "title": "Desktop Ghost Hands Self-Healing SmartScripts",
        "organs": (
            "ghost_hands_desktop",
            "smartscripts_cerebellum",
            "patch_tournament",
        ),
        "domain_fit": ("media_video", "game_graphics", "rust", "python"),
        "trajectory": "Drive native desktop tools deterministically via compiled SmartScripts and invoke patch tournaments when UI state drifts.",
        "why_impossible_alone": "Pure LLM GUI loops are slow and fragile; pure scripts break on minor UI changes without an adaptive tournament fallback.",
        "first_action_command": "fractalpus hands desktop",
        "activation_steps": (
            "Record native desktop actuation receipts in <repo>/.ops/ghost_hands_outcomes.jsonl.",
            "Compile stable steps into a versioned SmartScript.",
            "Route broken selectors into a scoped self-healing tournament.",
        ),
        "keywords": ("desktop", "native", "windows", "hdesk", "video", "edit", "blender", "unreal", "godot", "heal"),
    },
    {
        "combo_id": "browser_jev_visual_reflex",
        "title": "Browser Visual Reflex + Hosted Jev Gate",
        "organs": (
            "ghost_hands_browser",
            "hosted_jev",
            "smartscripts_cerebellum",
        ),
        "domain_fit": ("web_ui", "node_ts", "media_video"),
        "trajectory": "Capture deterministic multi-theme browser screenshots via SmartScripts and audit visual fidelity with hosted jev-1.16.0.",
        "why_impossible_alone": "Playwright alone passes broken layouts, manual screenshot review stalls PR velocity, and Jev without live renders has zero ground truth.",
        "first_action_command": "fractalpus hands browse",
        "activation_steps": (
            "Confirm browser binary availability in ghost_hands_probe.json.",
            "Configure hosted jev-1.16.0 for visual critique with receipt tracking.",
            "Wrap screenshot + critique into a reusable SmartScript.",
        ),
        "keywords": ("svg", "css", "theme", "dark", "light", "screenshot", "visual", "design", "browser", "playwright"),
    },
    {
        "combo_id": "unlimited_specialist_tournament",
        "title": "Uncapped Specialist Swarm Tournament",
        "organs": (
            "unlimited_parallel_bus",
            "emergent_specialization",
            "patch_tournament",
        ),
        "domain_fit": ("python", "rust", "node_ts", "go", "ml_data"),
        "trajectory": "Launch uncapped parallel specialist lanes with active overlays and let patch_tournament promote the highest-evidence winner.",
        "why_impossible_alone": "Artificially capped queues starve parallel search, generalist prompts repeat avoidable errors, and parallel work without tournament selection wastes compute.",
        "first_action_command": "fractalpus status",
        "activation_steps": (
            "Remove non-null integer caps from topology in <repo>/.ops/fractalpus.json.",
            "Activate proven role overlays and squads in <repo>/.ops/specialization/.",
            "Compare candidate branches via patch_tournament.",
        ),
        "keywords": ("swarm", "team", "squad", "specialist", "parallel", "unlimited", "scale", "fleet", "bus"),
    },
    {
        "combo_id": "media_desktop_jev_studio",
        "title": "Cross-Surface Media Studio + Jev Critique",
        "organs": (
            "ghost_hands_desktop",
            "ghost_hands_browser",
            "hosted_jev",
        ),
        "domain_fit": ("media_video", "game_graphics", "web_ui"),
        "trajectory": "Coordinate desktop render apps with browser asset previews and score frame quality/pacing with hosted jev-1.16.0.",
        "why_impossible_alone": "CLI-only agents cannot inspect rendered frames or scrub timelines across native and web editors.",
        "first_action_command": "fractalpus hands status",
        "activation_steps": (
            "Verify both desktop and browser surfaces in ghost_hands_probe.json.",
            "Verify hosted jev-1.16.0 configuration for multimodal scoring.",
            "Route final frame checks through Tier-A isolated actuation.",
        ),
        "keywords": ("video", "media", "audio", "remotion", "ffmpeg", "timeline", "render", "animation", "studio", "frame"),
    },
    {
        "combo_id": "sleep_specialization_evolution",
        "title": "Sleep-Driven Emergent Squad Evolution",
        "organs": (
            "sleep_consolidation",
            "emergent_specialization",
            "unlimited_parallel_bus",
        ),
        "domain_fit": ("python", "rust", "node_ts", "go", "ml_data", "web_ui"),
        "trajectory": "Roll up completed shift outcomes during sleep consolidation into evolved overlays and persistent high-performing squads.",
        "why_impossible_alone": "Without sleep rollups, role telemetry piles up unread; without persisted squads, each wave re-invents team topology from scratch.",
        "first_action_command": "fractalpus rsi",
        "activation_steps": (
            "Collect verified role outcomes in <repo>/.ops/specialization/role_outcomes.jsonl.",
            "Synthesize overlays.jsonl and squads.jsonl during sleep consolidation.",
            "Inject overlay receipts into launched shift cards on the parallel bus.",
        ),
        "keywords": ("evolve", "overlay", "squad", "rsi", "learn", "memory", "telemetry", "specialize", "shift"),
    },
)

# ---------------------------------------------------------------------------
# Individual organ discovery helpers (read-only, zero subprocesses)
# ---------------------------------------------------------------------------


def _scan_recent_json_files(directory: Path, *, limit: int = _MAX_SHIFT_CARDS_SCAN) -> list[Path]:
    try:
        if not directory.is_dir():
            return []
        items: list[tuple[int, Path]] = []
        with os.scandir(directory) as it:
            for entry in it:
                if entry.name.lower().endswith(".json") and entry.is_file(follow_symlinks=False):
                    try:
                        mtime = entry.stat(follow_symlinks=False).st_mtime_ns
                    except OSError:
                        mtime = 0
                    items.append((mtime, Path(entry.path)))
        items.sort(key=lambda pair: pair[0], reverse=True)
        return [p for _, p in items[:limit]]
    except OSError:
        return []


def _record_has_overlay_injection(obj: Any) -> bool:
    """Return True if a shift card or receipt record proves overlay injection."""
    if not isinstance(obj, Mapping):
        return False
    sha = obj.get("overlay_receipt_sha256")
    if isinstance(sha, str) and sha.strip():
        return True
    for key in ("chosen_overlay_ids", "overlay_ids"):
        val = obj.get(key)
        if isinstance(val, (list, tuple)) and any(str(x).strip() for x in val):
            return True
    # Check nested conversation entries in registry JSON files.
    convs = obj.get("conversations")
    if isinstance(convs, list):
        for item in convs:
            if _record_has_overlay_injection(item):
                return True
    return False


def _discover_cul_binaries(repo_root: Path, ops_dir: Path) -> dict[str, Any]:
    """Discover cul_cli / culd presence without spawning subprocesses."""
    suffix = ".exe" if os.name == "nt" else ""
    found_cul_cli: str | None = None
    found_culd: str | None = None

    candidates_cli: list[Path] = []
    candidates_culd: list[Path] = []

    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        bin_dir = Path(local_appdata) / "fractalpus" / "bin"
        candidates_cli.append(bin_dir / f"cul_cli{suffix}")
        candidates_culd.append(bin_dir / f"culd{suffix}")
        if suffix:
            candidates_cli.append(bin_dir / "cul_cli")
            candidates_culd.append(bin_dir / "culd")

    release_dir = repo_root / "rust" / "cul" / "target" / "release"
    candidates_cli.append(release_dir / f"cul_cli{suffix}")
    candidates_culd.append(release_dir / f"culd{suffix}")

    for cand in candidates_cli:
        try:
            if cand.is_file():
                found_cul_cli = _sanitize_path_text(str(cand), repo_root=repo_root, ops_dir=ops_dir)
                break
        except OSError:
            continue

    for cand in candidates_culd:
        try:
            if cand.is_file():
                found_culd = _sanitize_path_text(str(cand), repo_root=repo_root, ops_dir=ops_dir)
                break
        except OSError:
            continue

    if found_cul_cli is None:
        w = shutil.which("cul_cli")
        if w:
            found_cul_cli = _sanitize_path_text(w, repo_root=repo_root, ops_dir=ops_dir)
    if found_culd is None:
        w = shutil.which("culd")
        if w:
            found_culd = _sanitize_path_text(w, repo_root=repo_root, ops_dir=ops_dir)

    return {
        "cul_cli_available": found_cul_cli is not None,
        "culd_available": found_culd is not None,
        "cul_cli_label": found_cul_cli,
        "culd_label": found_culd,
    }


def _discover_browser_binary(repo_root: Path, ops_dir: Path) -> dict[str, Any]:
    for name in ("chrome", "chromium", "google-chrome", "msedge", "firefox"):
        found = shutil.which(name)
        if found:
            return {
                "browser_available": True,
                "binary_label": _sanitize_path_text(found, repo_root=repo_root, ops_dir=ops_dir),
            }
    if os.name == "nt":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key, "").strip()
            if not base:
                continue
            for rel in (
                "Google/Chrome/Application/chrome.exe",
                "Microsoft/Edge/Application/msedge.exe",
                "Chromium/Application/chrome.exe",
            ):
                cand = Path(base) / rel
                try:
                    if cand.is_file():
                        return {
                            "browser_available": True,
                            "binary_label": _sanitize_path_text(
                                str(cand), repo_root=repo_root, ops_dir=ops_dir
                            ),
                        }
                except OSError:
                    continue
    return {"browser_available": False, "binary_label": None}


def _classify_cul_outcome_row(row: Mapping[str, Any]) -> str | None:
    """Classify a single cul_outcomes.jsonl row into 'browser', 'desktop', or None."""
    blob_parts = [
        str(row.get(k, "")).lower()
        for k in ("backend", "command", "surface", "channel", "modality", "engine")
    ]
    blob = " ".join(blob_parts)
    is_browser = any(tok in blob for tok in _BROWSER_TOKENS)
    is_desktop = any(tok in blob for tok in _DESKTOP_TOKENS)
    if is_browser and not is_desktop:
        return "browser"
    if is_desktop and not is_browser:
        return "desktop"
    if is_browser:
        return "browser"
    if is_desktop:
        return "desktop"
    return None


def _check_jev_configured(ops_dir: Path) -> tuple[bool, str]:
    """Check hosted jev-1.16.0 configuration by presence ONLY (never reads secrets)."""
    if os.environ.get("JEV_API_KEY", "").strip():
        return True, "env:JEV_API_KEY"
    env_key_file = os.environ.get("JEV_API_KEY_FILE", "").strip()
    if env_key_file:
        try:
            if Path(env_key_file).is_file():
                return True, "env:JEV_API_KEY_FILE"
        except OSError:
            pass
    local_cfg = _read_json_safe(ops_dir / "fractalpus.local.json")
    if local_cfg is not None:
        pointer = local_cfg.get("jev_key_file")
        if isinstance(pointer, str) and pointer.strip():
            cand = Path(pointer.strip())
            if not cand.is_absolute():
                cand = ops_dir / cand
            try:
                if cand.is_file():
                    return True, "config:fractalpus.local.json:jev_key_file"
            except OSError:
                pass
    return False, "none"


def _resolve_shift_dirs(
    ops_dir: Path,
    shifts_dir: str | Path | None,
    fractalpus_cfg: Mapping[str, Any] | None,
) -> list[Path]:
    """Resolve shift card directories without leaking unrelated global paths."""
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        try:
            key = os.path.normcase(str(p.resolve()))
        except OSError:
            key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            dirs.append(p)

    _add(ops_dir / "shifts")
    if shifts_dir is not None:
        sp = Path(shifts_dir)
        _add(sp if sp.is_absolute() else (ops_dir / sp))
    elif isinstance(fractalpus_cfg, Mapping):
        paths_cfg = fractalpus_cfg.get("paths")
        if isinstance(paths_cfg, Mapping):
            cfg_shifts = paths_cfg.get("shifts_dir")
            if isinstance(cfg_shifts, str) and cfg_shifts.strip():
                cp = Path(cfg_shifts.strip())
                _add(cp if cp.is_absolute() else (ops_dir / cp))
    return dirs


def _status_from_receipts(
    *,
    available: bool,
    receipt_count: int,
    latest_dt: datetime | None,
    now_utc: datetime,
    stale_hours: float,
) -> tuple[str, float | None]:
    age_h = _compute_age_hours(latest_dt, now_utc)
    if receipt_count > 0:
        if age_h is not None and age_h > stale_hours:
            return "dormant", age_h
        return "actuated", age_h
    if available:
        return "available_unexercised", age_h
    return "unavailable", age_h


def _is_proposed_record(row: Mapping[str, Any]) -> bool:
    state = str(row.get("state") or "").strip().lower()
    if state:
        return state == "proposed"
    status = str(row.get("status") or "").strip().lower()
    return status == "proposed"


def _is_active_overlay(row: Mapping[str, Any]) -> bool:
    state = str(row.get("state") or "").strip().lower()
    if state:
        return state == "active"
    if row.get("auto_activated") is False:
        return False
    status = str(row.get("status", "active")).strip().lower()
    if status in {"retired", "inactive", "archived", "deleted", "rejected", "disabled", "proposed"}:
        return False
    if row.get("active") is False or row.get("retired") is True:
        return False
    return True


def _is_active_squad(row: Mapping[str, Any]) -> bool:
    state = str(row.get("state") or "").strip().lower()
    if state:
        return state == "active"
    if row.get("auto_activated") is False:
        return False
    status = str(row.get("status", "active")).strip().lower()
    if status in {"retired", "inactive", "archived", "deleted", "rejected", "disabled", "proposed"}:
        return False
    if row.get("active") is False or row.get("retired") is True:
        return False
    return True


def _read_specialization_snapshot(
    ops_dir: Path,
    shift_dirs: Sequence[Path],
) -> dict[str, Any]:
    spec_dir = ops_dir / "specialization"
    role_outcomes, _ = _read_jsonl_tail(spec_dir / "role_outcomes.jsonl")
    overlays, _ = _read_jsonl_tail(spec_dir / "overlays.jsonl")
    squads, _ = _read_jsonl_tail(spec_dir / "squads.jsonl")
    sel_receipts, _ = _read_jsonl_tail(spec_dir / "selection_receipts.jsonl")

    active_overlays = [r for r in overlays if _is_active_overlay(r)]
    active_squads = [r for r in squads if _is_active_squad(r)]
    proposed_overlays_count = sum(1 for r in overlays if _is_proposed_record(r))
    proposed_squads_count = sum(1 for r in squads if _is_proposed_record(r))

    injected_count = 0
    latest_dt: datetime | None = None
    for row in role_outcomes:
        latest_dt = _max_dt(latest_dt, _resolve_timestamp_from_row(row))
    for row in sel_receipts:
        latest_dt = _max_dt(latest_dt, _resolve_timestamp_from_row(row))
        if _record_has_overlay_injection(row):
            injected_count += 1
    for row in overlays:
        latest_dt = _max_dt(latest_dt, _resolve_timestamp_from_row(row))
    for row in squads:
        latest_dt = _max_dt(latest_dt, _resolve_timestamp_from_row(row))

    shift_cards_scanned = 0
    for sdir in shift_dirs:
        for card_path in _scan_recent_json_files(sdir, limit=_MAX_SHIFT_CARDS_SCAN):
            shift_cards_scanned += 1
            card = _read_json_safe(card_path)
            if card is None:
                continue
            if _record_has_overlay_injection(card):
                injected_count += 1

    return {
        "role_outcomes_count": len(role_outcomes),
        "overlays_total_count": len(overlays),
        "active_overlays_count": len(active_overlays),
        "proposed_overlays_count": proposed_overlays_count,
        "active_overlays": active_overlays,
        "squads_total_count": len(squads),
        "active_squads_count": len(active_squads),
        "proposed_squads_count": proposed_squads_count,
        "active_squads": active_squads,
        "selection_receipts_count": len(sel_receipts),
        "injected_overlay_receipts_count": injected_count,
        "shift_cards_scanned": shift_cards_scanned,
        "latest_dt": latest_dt,
    }


def discover_live_organs(
    repo_root: str | Path = ".",
    ops_dir: str | Path | None = None,
    *,
    stale_hours: float = DEFAULT_STALE_HOURS,
    shifts_dir: str | Path | None = None,
    now_utc: datetime | None = None,
) -> OrganGraph:
    """Discover live status and receipt telemetry for all 11 canonical organs.

    Read-only, zero subprocesses, bounded JSONL tail reads (<= 256 KiB).
    """
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    resolved_ops = _resolve_ops_dir(root, ops_dir).resolve()
    now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    stale_limit = max(0.0, float(stale_hours))

    repo_profile = _detect_repo_profile(root, resolved_ops)
    fractalpus_cfg = _read_json_safe(resolved_ops / "fractalpus.json")
    probe = _read_json_safe(resolved_ops / "ghost_hands_probe.json")
    shift_dirs = _resolve_shift_dirs(resolved_ops, shifts_dir, fractalpus_cfg)

    # Read ghost_hands_outcomes.jsonl (with legacy cul_outcomes.jsonl fallback) once and partition into browser vs desktop receipts.
    _gh_outcomes = resolved_ops / "ghost_hands_outcomes.jsonl"
    _outcomes_path = _gh_outcomes if _gh_outcomes.is_file() else (resolved_ops / "cul_outcomes.jsonl")
    cul_rows, cul_truncated = _read_jsonl_tail(_outcomes_path)
    browser_count = 0
    browser_latest: datetime | None = None
    desktop_count = 0
    desktop_latest: datetime | None = None
    for row in cul_rows:
        kind = _classify_cul_outcome_row(row)
        dt = _resolve_timestamp_from_row(row)
        if kind == "browser":
            browser_count += 1
            browser_latest = _max_dt(browser_latest, dt)
        elif kind == "desktop":
            desktop_count += 1
            desktop_latest = _max_dt(desktop_latest, dt)

    organs: dict[str, OrganNode] = {}

    # 1. ghost_hands_desktop
    _flat_desk_keys = (
        "cul_cli_available",
        "culd_available",
        "native_backend_available",
        "cul_cli_path",
        "culd_path",
    )
    desk_probe: Mapping[str, Any] | None = None
    if probe is not None and isinstance(probe.get("desktop"), Mapping):
        desk_probe = probe["desktop"]
    elif probe is not None and any(k in probe for k in _flat_desk_keys):
        desk_probe = probe

    if desk_probe is not None:
        cul_cli_avail = bool(desk_probe.get("cul_cli_available"))
        culd_avail = bool(desk_probe.get("culd_available"))
        native_backend_avail = bool(desk_probe.get("native_backend_available"))
        desk_available = cul_cli_avail or culd_avail or native_backend_avail
        cul_cli_label = (
            _sanitize_path_text(str(desk_probe.get("cul_cli_path")), repo_root=root, ops_dir=resolved_ops)
            if desk_probe.get("cul_cli_path")
            else None
        )
        culd_label = (
            _sanitize_path_text(str(desk_probe.get("culd_path")), repo_root=root, ops_dir=resolved_ops)
            if desk_probe.get("culd_path")
            else None
        )
        probe_source = "ghost_hands_probe.json"
        probe_tiers = list(desk_probe.get("tiers") or []) if isinstance(desk_probe.get("tiers"), list) else []
    else:
        bins = _discover_cul_binaries(root, resolved_ops)
        cul_cli_avail = bool(bins["cul_cli_available"])
        culd_avail = bool(bins["culd_available"])
        native_backend_avail = cul_cli_avail and culd_avail
        desk_available = cul_cli_avail or culd_avail
        cul_cli_label = bins["cul_cli_label"]
        culd_label = bins["culd_label"]
        probe_source = "filesystem_fallback"
        probe_tiers = []

    desk_status, desk_age = _status_from_receipts(
        available=desk_available,
        receipt_count=desktop_count,
        latest_dt=desktop_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["ghost_hands_desktop"] = OrganNode(
        organ_id="ghost_hands_desktop",
        display_name="Ghost Hands Desktop (Native)",
        category="actuation",
        status=desk_status,
        available=desk_available,
        actuated=desk_status == "actuated",
        receipt_count=desktop_count,
        latest_receipt_utc=_format_utc(desktop_latest),
        receipt_age_hours=desk_age,
        cost_usd_est=None,
        evidence={
            "probe_source": probe_source,
            "cul_cli_available": cul_cli_avail,
            "culd_available": culd_avail,
            "native_backend_available": native_backend_avail,
            "cul_cli_path": cul_cli_label,
            "culd_path": culd_label,
            "tiers": probe_tiers,
            "module_desktop_matrix": _module_available("fractalpus.ghost_hands.desktop_matrix"),
            "module_ghost_hands": _module_available("fractalpus.ghost_hands.ghost_hands"),
            "cul_outcomes_tail_truncated": cul_truncated,
        },
        activation_command="fractalpus hands status",
        evidence_class="live_local_os_or_fs",
    )

    # 2. ghost_hands_browser
    _flat_br_keys = (
        "browser_available",
        "binary_path",
        "binary_name",
        "persistent_profile_dir",
        "cdp_live",
    )
    br_probe: Mapping[str, Any] | None = None
    if probe is not None and isinstance(probe.get("browser"), Mapping):
        br_probe = probe["browser"]
    elif probe is not None and any(k in probe for k in _flat_br_keys):
        br_probe = probe

    if br_probe is not None:
        br_available = bool(br_probe.get("browser_available"))
        cdp_live = bool(br_probe.get("cdp_live"))
        br_binary_label = (
            _sanitize_path_text(str(br_probe.get("binary_path")), repo_root=root, ops_dir=resolved_ops)
            if br_probe.get("binary_path")
            else None
        )
        br_probe_source = "ghost_hands_probe.json"
    else:
        br_info = _discover_browser_binary(root, resolved_ops)
        br_available = bool(br_info["browser_available"])
        cdp_live = False
        br_binary_label = br_info["binary_label"]
        br_probe_source = "filesystem_fallback"

    br_status, br_age = _status_from_receipts(
        available=br_available,
        receipt_count=browser_count,
        latest_dt=browser_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["ghost_hands_browser"] = OrganNode(
        organ_id="ghost_hands_browser",
        display_name="Ghost Hands Browser (Real CDP / Playwright)",
        category="actuation",
        status=br_status,
        available=br_available,
        actuated=br_status == "actuated",
        receipt_count=browser_count,
        latest_receipt_utc=_format_utc(browser_latest),
        receipt_age_hours=br_age,
        cost_usd_est=None,
        evidence={
            "probe_source": br_probe_source,
            "browser_available": br_available,
            "cdp_live": cdp_live,
            "binary_path": br_binary_label,
            "module_real_browser_bridge": _module_available("fractalpus.ghost_hands.real_browser_bridge"),
            "module_web_swarm": _module_available("fractalpus.ghost_hands.web_swarm"),
            "cul_outcomes_tail_truncated": cul_truncated,
        },
        activation_command="fractalpus hands browse",
        evidence_class="live_local_os_or_fs",
    )

    # 3. emergent_specialization
    spec_snap = _read_specialization_snapshot(resolved_ops, shift_dirs)
    spec_mod_avail = _module_available("fractalpus.specialization_selector")
    spec_role_count = int(spec_snap["role_outcomes_count"])
    spec_overlays_total = int(spec_snap["overlays_total_count"])
    spec_active_overlays = int(spec_snap["active_overlays_count"])
    spec_active_squads = int(spec_snap["active_squads_count"])
    spec_sel_count = int(spec_snap["selection_receipts_count"])
    spec_injected_count = int(spec_snap["injected_overlay_receipts_count"])
    spec_latest: datetime | None = spec_snap["latest_dt"]
    spec_age = _compute_age_hours(spec_latest, now)

    spec_available = spec_mod_avail or spec_role_count > 0 or spec_overlays_total > 0 or spec_active_squads > 0
    if spec_active_overlays > 0 and spec_injected_count > 0:
        spec_status = "actuated"
    elif spec_role_count > 0 and (spec_active_overlays == 0 or spec_injected_count == 0):
        spec_status = "telemetry_only"
    elif spec_available:
        spec_status = "available_unexercised"
    else:
        spec_status = "unavailable"

    organs["emergent_specialization"] = OrganNode(
        organ_id="emergent_specialization",
        display_name="Emergent Specialization & Squads",
        category="intelligence",
        status=spec_status,
        available=spec_available,
        actuated=spec_status == "actuated",
        receipt_count=spec_role_count + spec_sel_count,
        latest_receipt_utc=_format_utc(spec_latest),
        receipt_age_hours=spec_age,
        cost_usd_est=None,
        evidence={
            "role_outcomes_count": spec_role_count,
            "overlays_total_count": spec_overlays_total,
            "active_overlays_count": spec_active_overlays,
            "active_squads_count": spec_active_squads,
            "selection_receipts_count": spec_sel_count,
            "injected_overlay_receipts_count": spec_injected_count,
            "shift_cards_scanned": int(spec_snap["shift_cards_scanned"]),
            "module_available": spec_mod_avail,
        },
        activation_command="fractalpus rsi",
        evidence_class="live_local_os_or_fs",
    )

    # 4. smartscripts_cerebellum
    ss_dir = resolved_ops / "smartscripts"
    ss_mod_avail = _module_available("fractalpus.smartscripts") or _module_available("fractalpus.smartscripts.runtime")
    compiled_ids: set[str] = set()
    ss_latest: datetime | None = None

    cap_index = _read_json_safe(ss_dir / "capability_index.json")
    if cap_index is not None:
        ss_latest = _max_dt(ss_latest, _resolve_timestamp_from_row(cap_index))
        skills_list = cap_index.get("skills")
        if isinstance(skills_list, list):
            for entry in skills_list:
                if isinstance(entry, Mapping):
                    sid = str(entry.get("skill_id") or "").strip()
                    if sid:
                        compiled_ids.add(sid)

    try:
        if ss_dir.is_dir():
            with os.scandir(ss_dir) as it:
                for entry in it:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    sub = Path(entry.path)
                    if (sub / "active.json").is_file() or any(sub.glob("v*.manifest.json")):
                        compiled_ids.add(entry.name)
    except OSError:
        pass

    exec_receipts_rows: list[dict[str, Any]] = []
    for fname in ("exec_receipts.jsonl", "execution_receipts.jsonl"):
        rows, _ = _read_jsonl_tail(ss_dir / fname)
        exec_receipts_rows.extend(rows)
    for row in exec_receipts_rows:
        ss_latest = _max_dt(ss_latest, _resolve_timestamp_from_row(row))
    exec_receipts_count = len(exec_receipts_rows)

    cog_traces_count, cog_traces_truncated = _count_jsonl_nonempty_tail(
        resolved_ops / "cognitive_traces.jsonl"
    )
    compiled_count = len(compiled_ids)
    ss_available = ss_mod_avail or compiled_count > 0 or ss_dir.is_dir()

    if cog_traces_count >= 5 and compiled_count == 0:
        ss_status = "telemetry_only"
    elif compiled_count > 0 and exec_receipts_count > 0:
        ss_status = "actuated"
    elif ss_available:
        ss_status = "available_unexercised"
    else:
        ss_status = "unavailable"

    ss_age = _compute_age_hours(ss_latest, now)
    organs["smartscripts_cerebellum"] = OrganNode(
        organ_id="smartscripts_cerebellum",
        display_name="SmartScripts Cerebellum",
        category="automation",
        status=ss_status,
        available=ss_available,
        actuated=ss_status == "actuated",
        receipt_count=exec_receipts_count,
        latest_receipt_utc=_format_utc(ss_latest),
        receipt_age_hours=ss_age,
        cost_usd_est=None,
        evidence={
            "compiled_scripts_count": compiled_count,
            "compiled_script_ids": sorted(compiled_ids),
            "execution_receipts_count": exec_receipts_count,
            "cognitive_traces_count": cog_traces_count,
            "cognitive_traces_tail_truncated": cog_traces_truncated,
            "module_available": ss_mod_avail,
            "auto_composer_available": _module_available(
                "fractalpus.smartscripts.auto_composer"
            ),
        },
        activation_command="fractalpus smartscripts mine",
        evidence_class="live_local_os_or_fs",
    )

    # 5. hosted_jev (presence check ONLY; never reads key bytes or .env)
    jev_configured, jev_config_source = _check_jev_configured(resolved_ops)
    jev_mod_avail = _module_available("fractalpus.jev_adapter")
    jev_rows, jev_truncated = _read_jsonl_tail(resolved_ops / "jev_receipts.jsonl")
    jev_ok_count = 0
    jev_priced_calls = 0
    jev_cost_total = 0.0
    jev_latest: datetime | None = None
    jev_models_seen: set[str] = set()
    for row in jev_rows:
        dt = _resolve_timestamp_from_row(row)
        jev_latest = _max_dt(jev_latest, dt)
        if str(row.get("status", "")).strip().lower() == "ok":
            jev_ok_count += 1
        cost_val = row.get("cost_usd_est")
        if cost_val is None:
            cost_val = row.get("cost_usd")
        if isinstance(cost_val, (int, float)) and not isinstance(cost_val, bool):
            jev_priced_calls += 1
            jev_cost_total += float(cost_val)
        mname = row.get("answered_model") or row.get("model")
        if isinstance(mname, str) and mname.strip():
            jev_models_seen.add(mname.strip())

    jev_age = _compute_age_hours(jev_latest, now)
    jev_available = jev_configured or jev_mod_avail
    if jev_ok_count > 0:
        if jev_age is not None and jev_age > stale_limit:
            jev_status = "dormant"
        else:
            jev_status = "actuated"
    elif jev_rows:
        jev_status = "telemetry_only"
    elif jev_available:
        jev_status = "available_unexercised"
    else:
        jev_status = "unavailable"

    organs["hosted_jev"] = OrganNode(
        organ_id="hosted_jev",
        display_name="Hosted Jev Judge (jev-1.16.0)",
        category="intelligence",
        status=jev_status,
        available=jev_available,
        actuated=jev_status == "actuated",
        receipt_count=len(jev_rows),
        latest_receipt_utc=_format_utc(jev_latest),
        receipt_age_hours=jev_age,
        cost_usd_est=round(jev_cost_total, 6) if jev_priced_calls > 0 else None,
        evidence={
            "configured": jev_configured,
            "config_source": jev_config_source,
            "model": "jev-1.16.0",
            "models_seen": sorted(jev_models_seen),
            "ok_count": jev_ok_count,
            "priced_calls": jev_priced_calls,
            "receipts_tail_truncated": jev_truncated,
            "module_available": jev_mod_avail,
        },
        activation_command="fractalpus jev probe",
        evidence_class="live_local_os_or_fs",
    )

    # 6. repograph_wave_planner
    wp_mod_avail = _module_available("fractalpus.frontier.wave_planner")
    wave_plans_count = 0
    wp_latest: datetime | None = None
    waves_root = resolved_ops / "waves"
    if waves_root.is_dir():
        try:
            for plan_path in waves_root.rglob("plan.md"):
                wave_plans_count += 1
                try:
                    dt = datetime.fromtimestamp(plan_path.stat().st_mtime, tz=timezone.utc)
                    wp_latest = _max_dt(wp_latest, dt)
                except OSError:
                    pass
                if wave_plans_count >= _MAX_WAVE_PLANS_SCAN:
                    break
        except OSError:
            pass
    next_wave_file = resolved_ops / "next_wave_plan.json"
    if next_wave_file.is_file():
        wave_plans_count += 1
        try:
            wp_latest = _max_dt(
                wp_latest,
                datetime.fromtimestamp(next_wave_file.stat().st_mtime, tz=timezone.utc),
            )
        except OSError:
            pass
    has_code_graph_db = (resolved_ops / "code_graph.db").is_file()
    wp_available = wp_mod_avail or wave_plans_count > 0 or has_code_graph_db
    wp_status, wp_age = _status_from_receipts(
        available=wp_available,
        receipt_count=wave_plans_count,
        latest_dt=wp_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["repograph_wave_planner"] = OrganNode(
        organ_id="repograph_wave_planner",
        display_name="RepoGraph Wave Planner",
        category="planning",
        status=wp_status,
        available=wp_available,
        actuated=wp_status == "actuated",
        receipt_count=wave_plans_count,
        latest_receipt_utc=_format_utc(wp_latest),
        receipt_age_hours=wp_age,
        cost_usd_est=None,
        evidence={
            "module_available": wp_mod_avail,
            "wave_plans_count": wave_plans_count,
            "has_next_wave_plan": next_wave_file.is_file(),
            "has_code_graph_db": has_code_graph_db,
        },
        activation_command="python -m fractalpus.frontier.wave_planner --help",
        evidence_class="live_local_os_or_fs",
    )

    # 7. patch_tournament
    pt_mod_avail = _module_available("fractalpus.frontier.patch_tournament")
    tournaments_dir = resolved_ops / "tournaments"
    pt_count = 0
    pt_latest: datetime | None = None
    if tournaments_dir.is_dir():
        try:
            with os.scandir(tournaments_dir) as it:
                for entry in it:
                    pt_count += 1
                    try:
                        dt = datetime.fromtimestamp(
                            entry.stat(follow_symlinks=False).st_mtime, tz=timezone.utc
                        )
                        pt_latest = _max_dt(pt_latest, dt)
                    except OSError:
                        pass
                    if pt_count >= _MAX_SHIFT_CARDS_SCAN:
                        break
        except OSError:
            pass
    pt_available = pt_mod_avail or pt_count > 0
    pt_status, pt_age = _status_from_receipts(
        available=pt_available,
        receipt_count=pt_count,
        latest_dt=pt_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["patch_tournament"] = OrganNode(
        organ_id="patch_tournament",
        display_name="Patch Tournament Engine",
        category="verification",
        status=pt_status,
        available=pt_available,
        actuated=pt_status == "actuated",
        receipt_count=pt_count,
        latest_receipt_utc=_format_utc(pt_latest),
        receipt_age_hours=pt_age,
        cost_usd_est=None,
        evidence={
            "module_available": pt_mod_avail,
            "tournament_artifacts_count": pt_count,
        },
        activation_command="python -m fractalpus.frontier.patch_tournament --help",
        evidence_class="live_local_os_or_fs",
    )

    # 8. brownfield_exorcist
    ex_mod_avail = _module_available("fractalpus.exorcist")
    ex_skill_avail = (root / "skills" / "exorcise").is_dir() or (
        root / ".agents" / "skills" / "exorcise"
    ).is_dir()
    ex_dir = resolved_ops / "exorcism"
    ex_count = 0
    ex_latest: datetime | None = None
    if ex_dir.is_dir():
        try:
            with os.scandir(ex_dir) as it:
                for entry in it:
                    ex_count += 1
                    try:
                        dt = datetime.fromtimestamp(
                            entry.stat(follow_symlinks=False).st_mtime, tz=timezone.utc
                        )
                        ex_latest = _max_dt(ex_latest, dt)
                    except OSError:
                        pass
                    if ex_count >= _MAX_SHIFT_CARDS_SCAN:
                        break
        except OSError:
            pass
    ex_available = ex_mod_avail or ex_skill_avail or ex_count > 0
    ex_status, ex_age = _status_from_receipts(
        available=ex_available,
        receipt_count=ex_count,
        latest_dt=ex_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["brownfield_exorcist"] = OrganNode(
        organ_id="brownfield_exorcist",
        display_name="Brownfield Exorcist",
        category="hygiene",
        status=ex_status,
        available=ex_available,
        actuated=ex_status == "actuated",
        receipt_count=ex_count,
        latest_receipt_utc=_format_utc(ex_latest),
        receipt_age_hours=ex_age,
        cost_usd_est=None,
        evidence={
            "module_available": ex_mod_avail,
            "skill_available": ex_skill_avail,
            "exorcism_receipts_count": ex_count,
            "legacy_rule_files": list(repo_profile.legacy_rule_files),
            "legacy_rule_files_count": len(repo_profile.legacy_rule_files),
        },
        activation_command="fractalpus doctor",
        evidence_class="live_local_os_or_fs",
    )

    # 9. living_docs_sync
    ld_mod_avail = _module_available("fractalpus.roadmap_sync")
    ld_script_avail = (root / "scripts" / "sync_living_docs.py").is_file()
    ld_manifest_root = root / "LIVING_DOCS_MANIFEST.json"
    ld_manifest_ops = resolved_ops / "living_docs_manifest.json"
    ld_manifest_path = (
        ld_manifest_root if ld_manifest_root.is_file() else (ld_manifest_ops if ld_manifest_ops.is_file() else None)
    )
    ld_count = 0
    ld_latest: datetime | None = None
    if ld_manifest_path is not None:
        ld_count = 1
        try:
            ld_latest = datetime.fromtimestamp(ld_manifest_path.stat().st_mtime, tz=timezone.utc)
        except OSError:
            pass
    ld_available = ld_mod_avail or ld_script_avail or ld_manifest_path is not None
    ld_status, ld_age = _status_from_receipts(
        available=ld_available,
        receipt_count=ld_count,
        latest_dt=ld_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["living_docs_sync"] = OrganNode(
        organ_id="living_docs_sync",
        display_name="Living Docs Sync",
        category="hygiene",
        status=ld_status,
        available=ld_available,
        actuated=ld_status == "actuated",
        receipt_count=ld_count,
        latest_receipt_utc=_format_utc(ld_latest),
        receipt_age_hours=ld_age,
        cost_usd_est=None,
        evidence={
            "module_available": ld_mod_avail,
            "script_available": ld_script_avail,
            "manifest_present": ld_manifest_path is not None,
        },
        activation_command="python -m fractalpus.roadmap_sync --help",
        evidence_class="live_local_os_or_fs",
    )

    # 10. sleep_consolidation
    sl_mod_avail = _module_available("fractalpus.consolidation.sleep_engine")
    sl_count = 0
    sl_latest: datetime | None = None
    sl_dir = resolved_ops / "consolidation"
    if sl_dir.is_dir():
        try:
            with os.scandir(sl_dir) as it:
                for entry in it:
                    sl_count += 1
                    try:
                        dt = datetime.fromtimestamp(
                            entry.stat(follow_symlinks=False).st_mtime, tz=timezone.utc
                        )
                        sl_latest = _max_dt(sl_latest, dt)
                    except OSError:
                        pass
                    if sl_count >= _MAX_SHIFT_CARDS_SCAN:
                        break
        except OSError:
            pass
    for extra_file in (resolved_ops / "next_wave_plan.json", resolved_ops / "graveyard.jsonl"):
        if extra_file.is_file():
            sl_count += 1
            try:
                dt = datetime.fromtimestamp(extra_file.stat().st_mtime, tz=timezone.utc)
                sl_latest = _max_dt(sl_latest, dt)
            except OSError:
                pass
    rollups_dir = resolved_ops / "memory_rollups"
    rollups_count = 0
    if rollups_dir.is_dir():
        try:
            with os.scandir(rollups_dir) as it:
                for entry in it:
                    rollups_count += 1
                    try:
                        dt = datetime.fromtimestamp(
                            entry.stat(follow_symlinks=False).st_mtime, tz=timezone.utc
                        )
                        sl_latest = _max_dt(sl_latest, dt)
                    except OSError:
                        pass
                    if rollups_count >= _MAX_SHIFT_CARDS_SCAN:
                        break
        except OSError:
            pass
    sl_total_artifacts = sl_count + rollups_count
    sl_available = sl_mod_avail or sl_total_artifacts > 0
    sl_status, sl_age = _status_from_receipts(
        available=sl_available,
        receipt_count=sl_total_artifacts,
        latest_dt=sl_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["sleep_consolidation"] = OrganNode(
        organ_id="sleep_consolidation",
        display_name="Sleep Consolidation Engine",
        category="memory",
        status=sl_status,
        available=sl_available,
        actuated=sl_status == "actuated",
        receipt_count=sl_total_artifacts,
        latest_receipt_utc=_format_utc(sl_latest),
        receipt_age_hours=sl_age,
        cost_usd_est=None,
        evidence={
            "module_available": sl_mod_avail,
            "consolidation_artifacts_count": sl_count,
            "memory_rollups_count": rollups_count,
            "has_graveyard": (resolved_ops / "graveyard.jsonl").is_file(),
            "has_next_wave_plan": (resolved_ops / "next_wave_plan.json").is_file(),
        },
        activation_command="python -m fractalpus.consolidation.sleep_engine --help",
        evidence_class="live_local_os_or_fs",
    )

    # 11. unlimited_parallel_bus
    bus_mod_avail = _module_available("fractalpus.org_bus")
    topology = (
        fractalpus_cfg.get("topology")
        if isinstance(fractalpus_cfg, Mapping) and isinstance(fractalpus_cfg.get("topology"), Mapping)
        else {}
    )
    capped_keys = [
        k
        for k in _TOPOLOGY_CAP_KEYS
        if isinstance(topology.get(k), int) and not isinstance(topology.get(k), bool)
    ]
    shift_cards_count = int(spec_snap["shift_cards_scanned"])
    bus_latest: datetime | None = None
    for sdir in shift_dirs:
        for card_path in _scan_recent_json_files(sdir, limit=8):
            try:
                dt = datetime.fromtimestamp(card_path.stat().st_mtime, tz=timezone.utc)
                bus_latest = _max_dt(bus_latest, dt)
            except OSError:
                pass
    routing_rows, _ = _read_jsonl_tail(resolved_ops / "routing_ledger.jsonl")
    for row in routing_rows:
        bus_latest = _max_dt(bus_latest, _resolve_timestamp_from_row(row))
    bus_receipt_count = shift_cards_count + len(routing_rows)
    bus_available = bus_mod_avail or bool(topology) or bus_receipt_count > 0
    bus_status, bus_age = _status_from_receipts(
        available=bus_available,
        receipt_count=bus_receipt_count,
        latest_dt=bus_latest,
        now_utc=now,
        stale_hours=stale_limit,
    )
    organs["unlimited_parallel_bus"] = OrganNode(
        organ_id="unlimited_parallel_bus",
        display_name="Unlimited Parallel Bus",
        category="orchestration",
        status=bus_status,
        available=bus_available,
        actuated=bus_status == "actuated",
        receipt_count=bus_receipt_count,
        latest_receipt_utc=_format_utc(bus_latest),
        receipt_age_hours=bus_age,
        cost_usd_est=None,
        evidence={
            "module_available": bus_mod_avail,
            "capped_keys": capped_keys,
            "shift_cards_scanned": shift_cards_count,
            "routing_ledger_rows_tail": len(routing_rows),
        },
        activation_command="fractalpus status",
        evidence_class="live_local_os_or_fs",
    )

    # Preserve discovered organ insertion order without a static ID list.
    ordered_organs = dict(organs)
    counts = {st: 0 for st in ORGAN_STATUSES}
    for node in ordered_organs.values():
        if node.status in counts:
            counts[node.status] += 1
    total = len(ordered_organs)
    discovery_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    summary: dict[str, Any] = {
        "total_organs": total,
        "actuated_count": counts["actuated"],
        "available_unexercised_count": counts["available_unexercised"],
        "telemetry_only_count": counts["telemetry_only"],
        "dormant_count": counts["dormant"],
        "unavailable_count": counts["unavailable"],
        "actuation_ratio": round(counts["actuated"] / total, 4) if total else 0.0,
        "discovery_ms": discovery_ms,
    }

    return OrganGraph(
        schema_version=SCHEMA_VERSION,
        generated_utc=_format_utc(now) or "",
        repo_name=repo_profile.repo_name,
        repo_profile=repo_profile,
        organs=ordered_organs,
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Graph normalization helper (accepts OrganGraph or Mapping)
# ---------------------------------------------------------------------------


def _as_graph_dict(organ_graph: OrganGraph | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(organ_graph, OrganGraph):
        return organ_graph.to_dict()
    if isinstance(organ_graph, Mapping):
        return dict(organ_graph)
    raise TypeError(f"Expected OrganGraph or Mapping, got {type(organ_graph).__name__}")


def _get_organ_dict(graph_dict: Mapping[str, Any], organ_id: str) -> dict[str, Any]:
    organs_map = graph_dict.get("organs")
    if isinstance(organs_map, Mapping):
        node = organs_map.get(organ_id)
        if isinstance(node, OrganNode):
            return node.to_dict()
        if isinstance(node, Mapping):
            return dict(node)
    return {
        "organ_id": organ_id,
        "status": "unavailable",
        "available": False,
        "actuated": False,
        "receipt_count": 0,
        "evidence": {},
        "activation_command": "fractalpus status",
    }


def _combos_mentioning(organ_ids: Sequence[str]) -> tuple[str, ...]:
    target = set(organ_ids)
    hits: list[str] = []
    for spec in _BUILTIN_COMBO_SPECS:
        if target & set(spec["organs"]):
            hits.append(str(spec["combo_id"]))
    return tuple(hits)


# ---------------------------------------------------------------------------
# Dormancy Detector (10 canonical codes)
# ---------------------------------------------------------------------------


def detect_dormant_portals(
    organ_graph: OrganGraph | Mapping[str, Any],
) -> list[DormancyFinding]:
    """Inspect an OrganGraph (or dict) and return sorted P0->P1->P2 dormancy findings."""
    gd = _as_graph_dict(organ_graph)
    profile = gd.get("repo_profile") if isinstance(gd.get("repo_profile"), Mapping) else {}
    legacy_files = list(profile.get("legacy_rule_files") or [])

    findings: list[DormancyFinding] = []

    spec = _get_organ_dict(gd, "emergent_specialization")
    spec_ev = spec.get("evidence") if isinstance(spec.get("evidence"), Mapping) else {}
    role_outcomes = int(spec_ev.get("role_outcomes_count") or 0)
    active_overlays = int(spec_ev.get("active_overlays_count") or 0)
    active_squads = int(spec_ev.get("active_squads_count") or 0)
    injected_receipts = int(spec_ev.get("injected_overlay_receipts_count") or 0)

    # P0: SPECIALIZATION_TELEMETRY_WITHOUT_ACTUATION
    if spec.get("status") == "telemetry_only" or (
        role_outcomes > 0 and (active_overlays == 0 or injected_receipts == 0)
    ):
        findings.append(
            DormancyFinding(
                code="SPECIALIZATION_TELEMETRY_WITHOUT_ACTUATION",
                severity="P0",
                organ_id="emergent_specialization",
                title="Specialization collects telemetry without active overlay actuation",
                detail=(
                    f"Recorded {role_outcomes} role outcomes with {active_overlays} active overlays "
                    f"and {injected_receipts} injected overlay receipts."
                ),
                evidence={
                    "role_outcomes_count": role_outcomes,
                    "active_overlays_count": active_overlays,
                    "injected_overlay_receipts_count": injected_receipts,
                },
                activation_command="fractalpus rsi",
                unlocks_portal_combos=_combos_mentioning(("emergent_specialization",)),
            )
        )

    # P1: EMERGENT_SQUADS_UNSYNTHESIZED_WITH_OUTCOMES
    if role_outcomes > 0 and active_squads == 0:
        findings.append(
            DormancyFinding(
                code="EMERGENT_SQUADS_UNSYNTHESIZED_WITH_OUTCOMES",
                severity="P1",
                organ_id="emergent_specialization",
                title="Role outcomes exist with zero persisted emergent squads",
                detail=(
                    f"{role_outcomes} role outcomes recorded, but active_squads_count is 0 "
                    "in <repo>/.ops/specialization/squads.jsonl."
                ),
                evidence={
                    "role_outcomes_count": role_outcomes,
                    "active_squads_count": active_squads,
                },
                activation_command="fractalpus rsi",
                unlocks_portal_combos=_combos_mentioning(("emergent_specialization",)),
            )
        )

    # P1: DOWNSTREAM_BINARIES_MISSING & GHOST_HANDS_AVAILABLE_UNEXERCISED
    desk = _get_organ_dict(gd, "ghost_hands_desktop")
    br = _get_organ_dict(gd, "ghost_hands_browser")
    desk_avail = bool(desk.get("available"))
    br_avail = bool(br.get("available"))
    desk_status = str(desk.get("status", "unavailable"))
    br_status = str(br.get("status", "unavailable"))

    if not desk_avail:
        findings.append(
            DormancyFinding(
                code="DOWNSTREAM_BINARIES_MISSING",
                severity="P1",
                organ_id="ghost_hands_desktop",
                title="Native Ghost Hands desktop binaries (cul_cli/culd) not detected",
                detail=(
                    "Neither cul_cli nor culd is available in ghost_hands_probe.json, "
                    "<localappdata>/fractalpus/bin, PATH, or target/release."
                ),
                evidence={
                    "desktop_available": desk_avail,
                    "browser_available": br_avail,
                },
                activation_command="fractalpus hands status",
                unlocks_portal_combos=_combos_mentioning(("ghost_hands_desktop",)),
            )
        )

    unexercised_surfaces: list[str] = []
    if desk_avail and desk_status in {"available_unexercised", "dormant"}:
        unexercised_surfaces.append("ghost_hands_desktop")
    if br_avail and br_status in {"available_unexercised", "dormant"}:
        unexercised_surfaces.append("ghost_hands_browser")
    if unexercised_surfaces:
        primary_surface = unexercised_surfaces[0]
        findings.append(
            DormancyFinding(
                code="GHOST_HANDS_AVAILABLE_UNEXERCISED",
                severity="P1",
                organ_id=primary_surface,
                title="Live Ghost Hands surface is available but unexercised or stale",
                detail=(
                    f"Available surface(s) awaiting fresh actuation receipts: "
                    f"{', '.join(unexercised_surfaces)}."
                ),
                evidence={
                    "surfaces": unexercised_surfaces,
                    "desktop_status": desk_status,
                    "browser_status": br_status,
                },
                activation_command="fractalpus hands status",
                unlocks_portal_combos=_combos_mentioning(unexercised_surfaces),
            )
        )

    # P1: SMARTSCRIPTS_ZERO_COMPILED_DESPITE_REPEATED_TRACES
    ss = _get_organ_dict(gd, "smartscripts_cerebellum")
    ss_ev = ss.get("evidence") if isinstance(ss.get("evidence"), Mapping) else {}
    ss_compiled = int(ss_ev.get("compiled_scripts_count") or 0)
    ss_traces = int(ss_ev.get("cognitive_traces_count") or 0)
    if ss_compiled == 0 and ss_traces >= 5:
        findings.append(
            DormancyFinding(
                code="SMARTSCRIPTS_ZERO_COMPILED_DESPITE_REPEATED_TRACES",
                severity="P1",
                organ_id="smartscripts_cerebellum",
                title="Repeated cognitive traces exist with zero compiled SmartScripts",
                detail=(
                    f"Observed {ss_traces} cognitive traces in <repo>/.ops/cognitive_traces.jsonl "
                    "while compiled_scripts_count is 0."
                ),
                evidence={
                    "compiled_scripts_count": ss_compiled,
                    "cognitive_traces_count": ss_traces,
                },
                activation_command="fractalpus smartscripts mine",
                unlocks_portal_combos=_combos_mentioning(("smartscripts_cerebellum",)),
            )
        )

    # P1: PARALLEL_BUS_ARTIFICIALLY_CAPPED
    bus = _get_organ_dict(gd, "unlimited_parallel_bus")
    bus_ev = bus.get("evidence") if isinstance(bus.get("evidence"), Mapping) else {}
    capped_keys = [str(k) for k in (bus_ev.get("capped_keys") or [])]
    if capped_keys:
        findings.append(
            DormancyFinding(
                code="PARALLEL_BUS_ARTIFICIALLY_CAPPED",
                severity="P1",
                organ_id="unlimited_parallel_bus",
                title="Parallel bus topology has explicit integer concurrency caps",
                detail=(
                    "Set topology keys to null for unlimited dispatch: "
                    f"{', '.join(capped_keys)}."
                ),
                evidence={"capped_keys": capped_keys},
                activation_command="fractalpus status",
                unlocks_portal_combos=_combos_mentioning(("unlimited_parallel_bus",)),
            )
        )

    # P1: BROWNFIELD_RULES_UNEXORCISED
    ex = _get_organ_dict(gd, "brownfield_exorcist")
    if legacy_files and ex.get("status") != "actuated":
        findings.append(
            DormancyFinding(
                code="BROWNFIELD_RULES_UNEXORCISED",
                severity="P1",
                organ_id="brownfield_exorcist",
                title="Legacy agent rule files present without completed exorcism receipt",
                detail=(
                    f"Detected {len(legacy_files)} legacy rule file(s): "
                    f"{', '.join(legacy_files[:6])}."
                ),
                evidence={"legacy_rule_files": legacy_files},
                activation_command="fractalpus doctor",
                unlocks_portal_combos=_combos_mentioning(("brownfield_exorcist",)),
            )
        )

    # P2: HOSTED_JEV_UNCONFIGURED / HOSTED_JEV_AVAILABLE_UNEXERCISED
    jev = _get_organ_dict(gd, "hosted_jev")
    jev_ev = jev.get("evidence") if isinstance(jev.get("evidence"), Mapping) else {}
    jev_configured = bool(jev_ev.get("configured"))
    jev_status = str(jev.get("status", "unavailable"))
    jev_ok = int(jev_ev.get("ok_count") or 0)
    if not jev_configured and jev_status != "actuated":
        findings.append(
            DormancyFinding(
                code="HOSTED_JEV_UNCONFIGURED",
                severity="P2",
                organ_id="hosted_jev",
                title="Hosted Jev (jev-1.16.0) credentials are not configured",
                detail=(
                    "No JEV_API_KEY env var, JEV_API_KEY_FILE pointer, or "
                    "fractalpus.local.json jev_key_file detected (key contents never read)."
                ),
                evidence={"configured": False, "model": "jev-1.16.0"},
                activation_command="fractalpus jev probe",
                unlocks_portal_combos=_combos_mentioning(("hosted_jev",)),
            )
        )
    elif jev_configured and (jev_ok == 0 or jev_status in {"available_unexercised", "dormant", "telemetry_only"}):
        findings.append(
            DormancyFinding(
                code="HOSTED_JEV_AVAILABLE_UNEXERCISED",
                severity="P2",
                organ_id="hosted_jev",
                title="Hosted Jev (jev-1.16.0) is configured but unexercised or stale",
                detail=(
                    f"status={jev_status}, ok_count={jev_ok}. Run a probe to refresh "
                    "receipts with honest cost_usd_est telemetry."
                ),
                evidence={
                    "configured": True,
                    "model": "jev-1.16.0",
                    "ok_count": jev_ok,
                    "status": jev_status,
                },
                activation_command="fractalpus jev probe",
                unlocks_portal_combos=_combos_mentioning(("hosted_jev",)),
            )
        )

    # P2: SLEEP_CONSOLIDATION_STALE_OR_NEVER_RUN
    sl = _get_organ_dict(gd, "sleep_consolidation")
    sl_status = str(sl.get("status", "unavailable"))
    if sl_status in {"available_unexercised", "dormant", "telemetry_only"}:
        findings.append(
            DormancyFinding(
                code="SLEEP_CONSOLIDATION_STALE_OR_NEVER_RUN",
                severity="P2",
                organ_id="sleep_consolidation",
                title="Sleep consolidation has never run or its artifacts are stale",
                detail=(
                    f"sleep_consolidation status={sl_status}, "
                    f"receipt_count={int(sl.get('receipt_count') or 0)}."
                ),
                evidence={
                    "status": sl_status,
                    "receipt_count": int(sl.get("receipt_count") or 0),
                    "receipt_age_hours": sl.get("receipt_age_hours"),
                },
                activation_command="python -m fractalpus.consolidation.sleep_engine --help",
                unlocks_portal_combos=_combos_mentioning(("sleep_consolidation",)),
            )
        )

    findings.sort(key=lambda f: (_SEVERITY_RANK.get(f.severity, 9), f.code))
    return findings


# ---------------------------------------------------------------------------
# Portal Combo Recombinator (structural + pluggable semantic evaluator)
# ---------------------------------------------------------------------------


def _goal_to_text(goal_context: str | Mapping[str, Any]) -> str:
    if isinstance(goal_context, str):
        return goal_context.strip()
    if isinstance(goal_context, Mapping):
        try:
            return json.dumps(dict(goal_context), sort_keys=True, ensure_ascii=False)
        except Exception:
            return str(goal_context)
    return str(goal_context or "").strip()


def _partition_organs(
    organ_ids: Sequence[str],
    graph_dict: Mapping[str, Any],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], str]:
    """Mechanically partition combo organs into live/actuated/missing + truthful readiness."""
    live: list[str] = []
    actuated: list[str] = []
    missing: list[str] = []
    for oid in organ_ids:
        node = _get_organ_dict(graph_dict, oid)
        status = str(node.get("status", "unavailable"))
        available = bool(node.get("available"))
        if status == "actuated":
            actuated.append(oid)
            live.append(oid)
        elif available and status != "dormant":
            live.append(oid)
        else:
            missing.append(oid)

    if not missing:
        readiness = "ready_now"
    elif not live:
        readiness = "activate_to_unlock"
    else:
        readiness = "partial"
    return tuple(live), tuple(actuated), tuple(missing), readiness


def _score_combo_structural(
    organs: tuple[str, ...],
    live_organs: tuple[str, ...],
    actuated_organs: tuple[str, ...],
    domain_fit: tuple[str, ...],
    keywords: Sequence[str],
    repo_stacks: set[str],
    goal_lower: str,
) -> tuple[float, str]:
    total = max(1, len(organs))
    live_ratio = len(live_organs) / total
    actuated_ratio = len(actuated_organs) / total
    stack_hit = len(set(domain_fit) & repo_stacks) / max(1, len(domain_fit)) if domain_fit else 0.0
    kw_hits = sum(1 for kw in keywords if kw in goal_lower) if goal_lower else 0
    kw_bonus = min(0.24, kw_hits * 0.08)

    score = 0.25 + (0.30 * live_ratio) + (0.18 * actuated_ratio) + (0.12 * stack_hit) + kw_bonus
    score = max(0.05, min(0.99, round(score, 4)))

    reasons: list[str] = [f"{len(live_organs)}/{len(organs)} live"]
    if actuated_organs:
        reasons.append(f"{len(actuated_organs)} actuated")
    if stack_hit > 0:
        matched = sorted(set(domain_fit) & repo_stacks)
        reasons.append(f"stack fit: {', '.join(matched[:3])}")
    if kw_hits > 0:
        reasons.append(f"{kw_hits} goal signal(s)")
    return score, "; ".join(reasons)


def propose_portal_combos(
    organ_graph: OrganGraph | Mapping[str, Any],
    goal_context: str | Mapping[str, Any] = "",
    evaluator: Callable[..., Any] | None = None,
    *,
    max_combos: int | None = None,
) -> list[PortalCombo]:
    """Synthesize and rank 2-4 organ portal combos with optional semantic evaluator."""
    gd = _as_graph_dict(organ_graph)
    profile = gd.get("repo_profile") if isinstance(gd.get("repo_profile"), Mapping) else {}
    repo_stacks = {str(s) for s in (profile.get("stacks") or [])}
    goal_text = _goal_to_text(goal_context)
    goal_lower = goal_text.lower()
    cap = _normalize_limit(max_combos)

    combos: list[PortalCombo] = []
    for spec in _BUILTIN_COMBO_SPECS:
        organs_t = tuple(str(o) for o in spec["organs"])
        live_t, actuated_t, missing_t, readiness = _partition_organs(organs_t, gd)
        domain_fit_t = tuple(str(d) for d in spec["domain_fit"])
        score, rationale = _score_combo_structural(
            organs_t,
            live_t,
            actuated_t,
            domain_fit_t,
            spec.get("keywords") or (),
            repo_stacks,
            goal_lower,
        )
        combos.append(
            PortalCombo(
                combo_id=str(spec["combo_id"]),
                title=str(spec["title"]),
                organs=organs_t,
                live_organs=live_t,
                actuated_organs=actuated_t,
                missing_organs=missing_t,
                readiness=readiness,
                synergy_score=score,
                trajectory=str(spec["trajectory"]),
                domain_fit=domain_fit_t,
                why_impossible_alone=str(spec["why_impossible_alone"]),
                first_action_command=str(spec["first_action_command"]),
                activation_steps=tuple(str(s) for s in spec["activation_steps"]),
                source="structural_recombinator",
                rationale=rationale,
            )
        )

    combos.sort(key=lambda c: (-c.synergy_score, c.combo_id))

    if evaluator is not None and callable(evaluator):
        findings = detect_dormant_portals(gd)
        payload = {
            "goal_context": goal_context,
            "repo_profile": dict(profile),
            "organs": gd.get("organs", {}),
            "dormancy_findings": [f.to_dict() for f in findings],
            "candidate_combos": [c.to_dict() for c in combos],
        }
        try:
            eval_result = evaluator(payload)
            combos = _apply_combo_evaluator_result(combos, eval_result, gd)
        except Exception:
            # Graceful fallback to structural ranking.
            pass

    combos.sort(key=lambda c: (-c.synergy_score, c.combo_id))
    return _apply_limit(combos, cap)


def _apply_combo_evaluator_result(
    base_combos: list[PortalCombo],
    eval_result: Any,
    graph_dict: Mapping[str, Any],
) -> list[PortalCombo]:
    by_id: dict[str, PortalCombo] = {c.combo_id: c for c in base_combos}
    rankings: list[Any] = []
    novel_items: list[Any] = []

    if isinstance(eval_result, Mapping):
        raw_rankings = eval_result.get("rankings") or eval_result.get("combo_rankings") or []
        raw_novel = eval_result.get("novel_combos") or []
        if isinstance(raw_rankings, list):
            rankings = raw_rankings
        if isinstance(raw_novel, list):
            novel_items = raw_novel
    elif isinstance(eval_result, list):
        for item in eval_result:
            if not isinstance(item, Mapping):
                continue
            if item.get("combo_id") in by_id and not item.get("organs"):
                rankings.append(item)
            elif item.get("organs"):
                novel_items.append(item)
            else:
                rankings.append(item)
    else:
        return base_combos

    for entry in rankings:
        if not isinstance(entry, Mapping):
            continue
        cid = str(entry.get("combo_id") or "").strip()
        if cid not in by_id:
            continue
        old = by_id[cid]
        new_score = old.synergy_score
        raw_score = entry.get("synergy_score")
        if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
            new_score = max(0.0, min(1.0, float(raw_score)))
        new_rationale = str(entry.get("rationale") or old.rationale)
        by_id[cid] = PortalCombo(
            combo_id=old.combo_id,
            title=old.title,
            organs=old.organs,
            live_organs=old.live_organs,
            actuated_organs=old.actuated_organs,
            missing_organs=old.missing_organs,
            readiness=old.readiness,
            synergy_score=round(new_score, 4),
            trajectory=old.trajectory,
            domain_fit=old.domain_fit,
            why_impossible_alone=old.why_impossible_alone,
            first_action_command=old.first_action_command,
            activation_steps=old.activation_steps,
            source="semantic_evaluator",
            rationale=new_rationale,
        )

    valid_organ_ids = _known_organ_ids(graph_dict)
    for item in novel_items:
        if not isinstance(item, Mapping):
            continue
        raw_organs = item.get("organs")
        if not isinstance(raw_organs, (list, tuple)):
            continue
        cleaned_organs: list[str] = []
        for o in raw_organs:
            os_id = str(o).strip()
            if os_id in valid_organ_ids and os_id not in cleaned_organs:
                cleaned_organs.append(os_id)
        if len(cleaned_organs) < 2 or len(cleaned_organs) > 4:
            continue
        cid = str(item.get("combo_id") or "").strip()
        title = str(item.get("title") or "").strip()
        if not cid or not title:
            continue
        # Mechanically re-verify readiness against the live organ graph.
        live_t, actuated_t, missing_t, readiness = _partition_organs(cleaned_organs, graph_dict)
        raw_score = item.get("synergy_score", 0.75)
        score = (
            max(0.0, min(1.0, float(raw_score)))
            if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool)
            else 0.75
        )
        domain_fit_raw = item.get("domain_fit") or ()
        domain_fit_t = (
            tuple(str(d) for d in domain_fit_raw if str(d).strip())
            if isinstance(domain_fit_raw, (list, tuple))
            else ()
        )
        steps_raw = item.get("activation_steps") or ()
        steps_t = (
            tuple(str(s) for s in steps_raw if str(s).strip())
            if isinstance(steps_raw, (list, tuple))
            else ("Verify each organ status via fractalpus portals --json.",)
        )
        by_id[cid] = PortalCombo(
            combo_id=cid,
            title=title,
            organs=tuple(cleaned_organs),
            live_organs=live_t,
            actuated_organs=actuated_t,
            missing_organs=missing_t,
            readiness=readiness,
            synergy_score=round(score, 4),
            trajectory=str(item.get("trajectory") or ""),
            domain_fit=domain_fit_t,
            why_impossible_alone=str(item.get("why_impossible_alone") or ""),
            first_action_command=str(item.get("first_action_command") or "fractalpus status"),
            activation_steps=steps_t,
            source="semantic_evaluator",
            rationale=str(item.get("rationale") or "Proposed by semantic evaluator."),
        )

    return list(by_id.values())


# ---------------------------------------------------------------------------
# Optional opt-in Hosted Jev evaluator bridge
# ---------------------------------------------------------------------------


def build_hosted_jev_evaluator(
    *,
    timeout_s: float = 4.0,
) -> Callable[[dict[str, Any]], dict[str, Any]] | None:
    """Return an opt-in evaluator backed by hosted jev-1.16.0, or None if unavailable."""
    try:
        from fractalpus import jev_adapter  # noqa: PLC0415
    except Exception:
        return None

    is_cfg_fn = getattr(jev_adapter, "is_configured", None)
    ask_pack_fn = getattr(jev_adapter, "ask_pack", None)
    if not callable(ask_pack_fn):
        return None
    if callable(is_cfg_fn):
        try:
            if not bool(is_cfg_fn()):
                return None
        except Exception:
            return None
    else:
        if not os.environ.get("JEV_API_KEY", "").strip():
            return None

    def _jev_eval(payload: dict[str, Any]) -> dict[str, Any]:
        candidates = payload.get("candidate_combos") or []
        combo_ids = [
            str(c.get("combo_id"))
            for c in candidates
            if isinstance(c, Mapping) and c.get("combo_id")
        ][:8]
        if not combo_ids:
            return {"rankings": [], "novel_combos": []}

        questions = [
            {
                "id": f"fit_{cid}",
                "type": "score",
                "instructions": (
                    f"Rate 0-1 how strongly portal combo '{cid}' unlocks the goal "
                    "given the live organ graph and dormancy findings."
                ),
            }
            for cid in combo_ids
        ]
        state = {
            "task": "portal_combo_ranking",
            "goal_context": payload.get("goal_context", ""),
            "repo_profile": payload.get("repo_profile", {}),
            "dormancy_codes": [
                f.get("code")
                for f in (payload.get("dormancy_findings") or [])
                if isinstance(f, Mapping)
            ],
            "candidate_combos": [
                {
                    "combo_id": c.get("combo_id"),
                    "title": c.get("title"),
                    "organs": c.get("organs"),
                    "readiness": c.get("readiness"),
                }
                for c in candidates[:8]
                if isinstance(c, Mapping)
            ],
        }
        decision = ask_pack_fn(
            state,
            questions,
            caller_scope="fractalpus.portal_composer.rank",
            timeout_s=float(timeout_s),
            emit_receipt=True,
        )
        if getattr(decision, "status", None) != "ok":
            return {"rankings": [], "novel_combos": []}
        answers = getattr(decision, "answers", None) or {}
        rankings: list[dict[str, Any]] = []
        if isinstance(answers, Mapping):
            for cid in combo_ids:
                ans = answers.get(f"fit_{cid}")
                val: float | None = None
                if isinstance(ans, (int, float)) and not isinstance(ans, bool):
                    val = float(ans)
                elif isinstance(ans, Mapping):
                    raw = ans.get("score", ans.get("value"))
                    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                        val = float(raw)
                if val is not None:
                    norm = val / 100.0 if val > 1.0 else val
                    rankings.append(
                        {
                            "combo_id": cid,
                            "synergy_score": round(max(0.0, min(1.0, norm)), 4),
                            "rationale": "Scored by hosted jev-1.16.0.",
                        }
                    )
        return {"rankings": rankings, "novel_combos": []}

    return _jev_eval


# ---------------------------------------------------------------------------
# Autonomic Skill Reflex Engine (< 15ms warm path)
# ---------------------------------------------------------------------------

_DOMAIN_BLUEPRINTS: dict[str, dict[str, Any]] = {
    "media_video": {
        "squad_id": "blueprint-media-studio",
        "name": "Media & Video Studio Squad",
        "roles": ("director", "timeline_engineer", "visual_qa_critic", "audio_sync_specialist"),
        "rationale": "Domain-native squad for frame-accurate rendering, pacing review, and cross-surface media verification.",
        "activation_hint": "fractalpus hands status",
        "keywords": ("video", "media", "audio", "remotion", "ffmpeg", "timeline", "animation", "render", "clip", "film"),
    },
    "web_ui": {
        "squad_id": "blueprint-web-ui-craft",
        "name": "Web UI & Visual Craft Squad",
        "roles": ("architect", "ui_builder", "visual_qa_critic", "accessibility_auditor"),
        "rationale": "Domain-native squad pairing real browser rendering with visual, dark/light theme, and a11y checks.",
        "activation_hint": "fractalpus hands browse",
        "keywords": ("web", "ui", "frontend", "react", "vue", "svelte", "css", "html", "svg", "browser", "playwright", "theme"),
    },
    "node_ts": {
        "squad_id": "blueprint-node-ts-builders",
        "name": "TypeScript Systems Squad",
        "roles": ("architect", "ts_builder", "contract_verifier", "integrator"),
        "rationale": "Domain-native squad for strict-typed TypeScript services, build health, and API contract safety.",
        "activation_hint": "fractalpus status",
        "keywords": ("typescript", "node", "npm", "pnpm", "vite", "next", "express", "tsconfig"),
    },
    "rust": {
        "squad_id": "blueprint-rust-systems",
        "name": "Rust Systems & Native Perf Squad",
        "roles": ("architect", "systems_engineer", "unsafe_auditor", "bench_verifier"),
        "rationale": "Domain-native squad focused on ownership safety, zero-copy hot paths, and deterministic native binaries.",
        "activation_hint": "fractalpus status",
        "keywords": ("rust", "cargo", "crate", "win32", "dxgi", "native", "binary", "culd", "cul_cli"),
    },
    "game_graphics": {
        "squad_id": "blueprint-game-graphics",
        "name": "Game & Graphics Simulation Squad",
        "roles": ("architect", "gameplay_engineer", "shader_qa_critic", "perf_profiler"),
        "rationale": "Domain-native squad combining frame-time profiling with real native window visual checks.",
        "activation_hint": "fractalpus hands desktop",
        "keywords": ("game", "shader", "godot", "unity", "unreal", "graphics", "vulkan", "directx", "3d", "canvas"),
    },
    "python": {
        "squad_id": "blueprint-python-core",
        "name": "Python Core Engineering Squad",
        "roles": ("architect", "builder", "verifier", "integrator"),
        "rationale": "Domain-native squad emphasizing stdlib portability, typed contracts, and independent pytest verification.",
        "activation_hint": "fractalpus status",
        "keywords": ("python", "pytest", "pyproject", "stdlib", "cli", "module", "package"),
    },
    "go": {
        "squad_id": "blueprint-go-services",
        "name": "Go Concurrency & Services Squad",
        "roles": ("architect", "go_builder", "race_verifier", "integrator"),
        "rationale": "Domain-native squad tuned for clean interfaces, race-free goroutines, and fast service builds.",
        "activation_hint": "fractalpus status",
        "keywords": ("golang", "go.mod", "goroutine", "grpc", "service"),
    },
    "ml_data": {
        "squad_id": "blueprint-ml-eval",
        "name": "ML & Evaluation Science Squad",
        "roles": ("researcher", "ml_engineer", "eval_firewall_auditor", "repro_verifier"),
        "rationale": "Domain-native squad enforcing holdout hygiene, leakage prevention, and honest statistical receipts.",
        "activation_hint": "fractalpus status",
        "keywords": ("ml", "model", "dataset", "train", "eval", "notebook", "torch", "embedding", "calibration"),
    },
    "general": {
        "squad_id": "blueprint-general-swarm",
        "name": "Balanced Engineering Swarm Squad",
        "roles": ("architect", "builder", "verifier", "integrator"),
        "rationale": "Balanced emergent squad for disjoint parallel execution with independent read-only verification.",
        "activation_hint": "fractalpus status",
        "keywords": (),
    },
}


def _keyword_matches(kw: str, task_lower: str) -> bool:
    if kw == "train":
        return bool(re.search(r"(?<!merge[-_ ])(?<![a-z0-9])train(?![a-z0-9])", task_lower))
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", task_lower))


def _detect_domain(repo_stacks: Sequence[str], task_lower: str) -> str:
    # Task text gets first priority so a media task inside a Python repo picks media_video.
    for domain in ("media_video", "game_graphics", "web_ui", "rust", "ml_data", "go", "node_ts", "python"):
        kws = _DOMAIN_BLUEPRINTS[domain]["keywords"]
        if any(_keyword_matches(kw, task_lower) for kw in kws):
            return domain
    for domain in ("media_video", "game_graphics", "web_ui", "rust", "ml_data", "go", "node_ts", "python"):
        if domain in repo_stacks:
            return domain
    return "general"


def _recommend_squad(
    *,
    active_squads: Sequence[Mapping[str, Any]],
    active_overlays: Sequence[Mapping[str, Any]],
    repo_stacks: Sequence[str],
    task_lower: str,
) -> SquadRecommendation:
    domain = _detect_domain(repo_stacks, task_lower)

    # Priority 1: persisted active squad from squads.jsonl
    if active_squads:
        best_sq: Mapping[str, Any] | None = None
        best_rank = -1
        for sq in active_squads:
            sq_candidates: list[str] = []
            for key in ("domain", "domain_signature", "task_family"):
                val = str(sq.get(key) or "").strip().lower()
                if val:
                    sq_candidates.append(val)
            raw_tfs = sq.get("task_families")
            if isinstance(raw_tfs, (list, tuple)):
                for tf in raw_tfs:
                    val = str(tf or "").strip().lower()
                    if val:
                        sq_candidates.append(val)
            rank = 0
            if any(c == domain or c in task_lower for c in sq_candidates):
                rank += 10
            if sq.get("verified_pass") is True:
                rank += 2
            else:
                pass_rate = sq.get("squad_pass_rate")
                if isinstance(pass_rate, (int, float)) and not isinstance(pass_rate, bool):
                    rank += int(pass_rate * 2)
            score_val = sq.get("score")
            if not isinstance(score_val, (int, float)) or isinstance(score_val, bool):
                score_val = sq.get("causal_synergy_score")
            if isinstance(score_val, (int, float)) and not isinstance(score_val, bool):
                rank += int(score_val * 5)
            if rank > best_rank:
                best_rank = rank
                best_sq = sq
        if best_sq is not None:
            roles_raw = best_sq.get("roles") or best_sq.get("members") or ("architect", "builder", "verifier")
            parsed_roles: list[str] = []
            parsed_role_oids: list[str] = []
            if isinstance(roles_raw, (list, tuple)):
                for r in roles_raw:
                    if isinstance(r, Mapping):
                        role_name = str(r.get("base_role") or r.get("role_id") or r.get("role") or "").strip()
                        if role_name:
                            parsed_roles.append(role_name)
                        role_oid = str(r.get("overlay_id") or "").strip()
                        if role_oid and role_oid not in parsed_role_oids:
                            parsed_role_oids.append(role_oid)
                    else:
                        role_name = str(r).strip()
                        if role_name:
                            parsed_roles.append(role_name)
            roles_t = tuple(parsed_roles) if parsed_roles else ("architect", "builder", "verifier")
            oids_raw = best_sq.get("overlay_ids") or ()
            oids_t = (
                tuple(str(o).strip() for o in oids_raw if str(o).strip())
                if isinstance(oids_raw, (list, tuple))
                else ()
            )
            if not oids_t and parsed_role_oids:
                oids_t = tuple(parsed_role_oids)
            return SquadRecommendation(
                squad_id=str(best_sq.get("squad_id") or best_sq.get("id") or "persisted-squad"),
                name=str(best_sq.get("name") or best_sq.get("title") or "Persisted Specialist Squad"),
                origin="persisted_squad",
                domain=str(best_sq.get("domain") or best_sq.get("domain_signature") or domain),
                roles=roles_t or ("architect", "builder", "verifier"),
                overlay_ids=oids_t,
                rationale=str(
                    best_sq.get("rationale")
                    or best_sq.get("reason")
                    or "Selected from persisted active squads in <repo>/.ops/specialization/squads.jsonl."
                ),
                activation_hint="fractalpus status",
            )

    # Priority 2: overlay-composed squad from overlays.jsonl
    if active_overlays:
        roles_seen: list[str] = []
        oids_seen: list[str] = []
        for ov in active_overlays:
            oid = str(ov.get("overlay_id") or ov.get("id") or "").strip()
            role = str(ov.get("base_role_affinity") or ov.get("role_id") or ov.get("role") or "").strip()
            if oid and oid not in oids_seen:
                oids_seen.append(oid)
            if role and role not in roles_seen:
                roles_seen.append(role)
        if not roles_seen:
            roles_seen = list(_DOMAIN_BLUEPRINTS[domain]["roles"])
        return SquadRecommendation(
            squad_id=f"overlay-composed-{domain}",
            name=f"Overlay-Composed {domain.replace('_', ' ').title()} Squad",
            origin="overlay_composed",
            domain=domain,
            roles=tuple(roles_seen),
            overlay_ids=tuple(oids_seen),
            rationale=f"Composed dynamically from {len(oids_seen)} active overlay(s) in <repo>/.ops/specialization/overlays.jsonl.",
            activation_hint="fractalpus rsi",
        )

    # Priority 3: domain-native emergent blueprint
    bp = _DOMAIN_BLUEPRINTS[domain]
    return SquadRecommendation(
        squad_id=str(bp["squad_id"]),
        name=str(bp["name"]),
        origin="emergent_blueprint",
        domain=domain,
        roles=tuple(bp["roles"]),
        overlay_ids=(),
        rationale=str(bp["rationale"]),
        activation_hint=str(bp["activation_hint"]),
    )


def _select_structural_skills(
    graph_dict: Mapping[str, Any],
    findings: Sequence[DormancyFinding],
    task_lower: str,
    max_skills: int | None = None,
) -> tuple[SkillReflexEntry, ...]:
    profile = graph_dict.get("repo_profile") if isinstance(graph_dict.get("repo_profile"), Mapping) else {}
    legacy_files = list(profile.get("legacy_rule_files") or [])
    finding_codes = {f.code for f in findings}
    desk = _get_organ_dict(graph_dict, "ghost_hands_desktop")
    br = _get_organ_dict(graph_dict, "ghost_hands_browser")
    ss = _get_organ_dict(graph_dict, "smartscripts_cerebellum")
    jev = _get_organ_dict(graph_dict, "hosted_jev")

    candidates: list[SkillReflexEntry] = []

    if "SPECIALIZATION_TELEMETRY_WITHOUT_ACTUATION" in finding_codes or "EMERGENT_SQUADS_UNSYNTHESIZED_WITH_OUTCOMES" in finding_codes:
        candidates.append(
            SkillReflexEntry(
                skill_id="emergent-specialization",
                trigger_reason="Role telemetry exists without active overlay/squad actuation.",
                priority=95,
                micro_instruction="Promote verified role outcomes into active overlays/squads and record overlay_receipt_sha256 on shift cards.",
                backing_organs=("emergent_specialization",),
                source="structural_physics",
            )
        )

    surface_task = any(
        kw in task_lower
        for kw in ("ui", "gui", "desktop", "browser", "visual", "screenshot", "video", "media", "game", "render", "svg", "css", "app")
    )
    if (bool(desk.get("available")) or bool(br.get("available"))) and (
        surface_task or "GHOST_HANDS_AVAILABLE_UNEXERCISED" in finding_codes
    ):
        backing = tuple(
            oid
            for oid, node in (("ghost_hands_desktop", desk), ("ghost_hands_browser", br))
            if bool(node.get("available"))
        )
        candidates.append(
            SkillReflexEntry(
                skill_id="ghost-hands",
                trigger_reason="Live desktop/browser surface available for real visual or GUI verification.",
                priority=92 if surface_task else 84,
                micro_instruction="Verify visual/GUI state on real desktop or browser surfaces via `fractalpus hands status` (Tier-A isolated).",
                backing_organs=backing or ("ghost_hands_desktop",),
                source="structural_physics",
            )
        )

    if legacy_files and "BROWNFIELD_RULES_UNEXORCISED" in finding_codes:
        candidates.append(
            SkillReflexEntry(
                skill_id="exorcise-brownfield",
                trigger_reason=f"{len(legacy_files)} legacy rule file(s) need migration into AGENTS.md.",
                priority=88,
                micro_instruction="Audit legacy rules (CLAUDE.md/.cursorrules/etc.) before dispatching parallel lanes to avoid conflicting constraints.",
                backing_organs=("brownfield_exorcist",),
                source="structural_physics",
            )
        )

    if "SMARTSCRIPTS_ZERO_COMPILED_DESPITE_REPEATED_TRACES" in finding_codes or any(
        kw in task_lower for kw in ("repeat", "automate", "script", "workflow", "mine", "compile")
    ):
        candidates.append(
            SkillReflexEntry(
                skill_id="smartscripts-compile",
                trigger_reason="Repeated cognitive traces or automation task detected.",
                priority=86 if "SMARTSCRIPTS_ZERO_COMPILED_DESPITE_REPEATED_TRACES" in finding_codes else 78,
                micro_instruction="Mine repeated sequences from cognitive_traces.jsonl into compiled deterministic SmartScripts.",
                backing_organs=("smartscripts_cerebellum",),
                source="structural_physics",
            )
        )

    if any(kw in task_lower for kw in ("refactor", "bug", "compete", "tournament", "architecture", "design", "risk")):
        backing_pt = ("patch_tournament", "hosted_jev") if bool(jev.get("available")) else ("patch_tournament", "repograph_wave_planner")
        candidates.append(
            SkillReflexEntry(
                skill_id="patch-tournament",
                trigger_reason="High-leverage change or architectural decision benefits from competing candidates.",
                priority=82,
                micro_instruction="Compare disjoint candidate fixes via patch_tournament before merging hub changes.",
                backing_organs=backing_pt,
                source="structural_physics",
            )
        )

    if any(kw in task_lower for kw in ("docs", "readme", "release", "roadmap", "manifest", "pr")):
        candidates.append(
            SkillReflexEntry(
                skill_id="living-docs-sync",
                trigger_reason="Documentation, release, or PR task benefits from manifest sync.",
                priority=76,
                micro_instruction="Check living docs manifest and keep README/diagram facts aligned with merged code.",
                backing_organs=("living_docs_sync",),
                source="structural_physics",
            )
        )

    if "PARALLEL_BUS_ARTIFICIALLY_CAPPED" in finding_codes:
        candidates.append(
            SkillReflexEntry(
                skill_id="unlimited-bus-uncap",
                trigger_reason="Topology config contains explicit integer concurrency caps.",
                priority=80,
                micro_instruction="Clear non-null integer topology caps in fractalpus.json to restore uncapped parallel dispatch.",
                backing_organs=("unlimited_parallel_bus",),
                source="structural_physics",
            )
        )

    # Always include a concise foundational reflex so 1..max_skills is guaranteed non-empty.
    candidates.append(
        SkillReflexEntry(
            skill_id="portal-compose",
            trigger_reason="Combine live organs rather than running tools in isolation.",
            priority=70,
            micro_instruction="Before single-tool execution, compose 2+ live organs (actuation, specialization, verification) with honest receipts.",
            backing_organs=tuple(
                oid for oid in ("repograph_wave_planner", "unlimited_parallel_bus")
                if bool(_get_organ_dict(graph_dict, oid).get("available"))
            ) or ("unlimited_parallel_bus",),
            source="structural_physics",
        )
    )

    if bool(ss.get("actuated")):
        candidates.append(
            SkillReflexEntry(
                skill_id="smartscripts-reuse",
                trigger_reason="Compiled SmartScripts with execution receipts are active.",
                priority=68,
                micro_instruction="Prefer already-compiled SmartScripts over re-issuing manual multi-step shell sequences.",
                backing_organs=("smartscripts_cerebellum",),
                source="structural_physics",
            )
        )

    dedup: dict[str, SkillReflexEntry] = {}
    for entry in sorted(candidates, key=lambda e: (-e.priority, e.skill_id)):
        if entry.skill_id not in dedup:
            dedup[entry.skill_id] = entry
    return tuple(_apply_limit(list(dedup.values()), max_skills))


def _render_hook_injection_text(
    *,
    repo_name: str,
    skills: Sequence[SkillReflexEntry],
    combos: Sequence[PortalCombo],
    dormancy_alerts: Sequence[DormancyFinding],
    squad: SquadRecommendation | None,
    max_chars: int,
    repo_root: Path,
    ops_dir: Path,
) -> str:
    limit = max(64, int(max_chars))
    lines: list[str] = [f"[PORTAL REFLEX | {repo_name}]"]
    if skills:
        lines.append("Skills:")
        for s in skills:
            lines.append(f"- {s.skill_id}: {s.micro_instruction}")
    if squad is not None:
        lines.append(
            f"Squad: {squad.name} ({squad.origin}, domain={squad.domain}, roles={','.join(squad.roles)})"
        )
    if combos:
        top = combos[0]
        lines.append(
            f"Top Combo: {top.combo_id} [{top.readiness} {top.synergy_score:.2f}] -> {top.first_action_command}"
        )
    if dormancy_alerts:
        alert_str = ", ".join(f"{a.severity}:{a.code}" for a in dormancy_alerts[:3])
        lines.append(f"Alerts: {alert_str}")

    raw_text = _sanitize_path_text("\n".join(lines), repo_root=repo_root, ops_dir=ops_dir)
    if len(raw_text) <= limit:
        return raw_text

    # Trim cleanly to <= limit characters on line boundary first, then ellipsis.
    kept: list[str] = []
    running = 0
    for ln in raw_text.splitlines():
        add_len = len(ln) + (1 if kept else 0)
        if running + add_len <= limit:
            kept.append(ln)
            running += add_len
        else:
            break
    if kept:
        joined = "\n".join(kept)
        if len(joined) <= limit:
            return joined
    if limit <= 3:
        return raw_text[:limit]
    return raw_text[: limit - 3].rstrip() + "..."


def _reflex_cache_key(root: Path, resolved_ops: Path) -> tuple[Any, ...]:
    watched = (
        resolved_ops / "ghost_hands_probe.json",
        resolved_ops / "cul_outcomes.jsonl",
        resolved_ops / "jev_receipts.jsonl",
        resolved_ops / "cognitive_traces.jsonl",
        resolved_ops / "fractalpus.json",
        resolved_ops / "fractalpus.local.json",
        resolved_ops / "MISSION.json",
        resolved_ops / "specialization" / "role_outcomes.jsonl",
        resolved_ops / "specialization" / "overlays.jsonl",
        resolved_ops / "specialization" / "squads.jsonl",
        resolved_ops / "specialization" / "selection_receipts.jsonl",
        resolved_ops / "smartscripts" / "capability_index.json",
        resolved_ops / "smartscripts" / "exec_receipts.jsonl",
        resolved_ops / "smartscripts" / "execution_receipts.jsonl",
    )
    mtimes = tuple(_safe_mtime_ns(p) for p in watched)
    return (os.path.normcase(str(root)), os.path.normcase(str(resolved_ops)), mtimes)


def _get_cached_structural_state(root: Path, resolved_ops: Path) -> dict[str, Any]:
    key = _reflex_cache_key(root, resolved_ops)
    with _CACHE_LOCK:
        cached = _STRUCTURAL_REFLEX_CACHE.get(key)
        if cached is not None:
            _STRUCTURAL_REFLEX_CACHE.move_to_end(key)
            return cached

    graph = discover_live_organs(root, resolved_ops)
    findings = detect_dormant_portals(graph)
    cfg = _read_json_safe(resolved_ops / "fractalpus.json")
    spec_snap = _read_specialization_snapshot(resolved_ops, _resolve_shift_dirs(resolved_ops, None, cfg))
    bundle = {
        "graph": graph,
        "graph_dict": graph.to_dict(),
        "findings": findings,
        "active_squads": spec_snap["active_squads"],
        "active_overlays": spec_snap["active_overlays"],
        "persisted_squads_count": int(spec_snap["active_squads_count"]),
        "active_overlays_count": int(spec_snap["active_overlays_count"]),
    }
    with _CACHE_LOCK:
        _STRUCTURAL_REFLEX_CACHE[key] = bundle
        _STRUCTURAL_REFLEX_CACHE.move_to_end(key)
        while len(_STRUCTURAL_REFLEX_CACHE) > _MAX_CACHE_ENTRIES:
            _STRUCTURAL_REFLEX_CACHE.popitem(last=False)
    return bundle


def _apply_reflex_evaluator(
    eval_result: Any,
    skills: tuple[SkillReflexEntry, ...],
    squad: SquadRecommendation | None,
    max_skills: int | None = None,
    *,
    valid_organ_ids: set[str] | None = None,
) -> tuple[tuple[SkillReflexEntry, ...], SquadRecommendation | None]:
    if not isinstance(eval_result, Mapping):
        return skills, squad

    allowed_organs = valid_organ_ids if valid_organ_ids is not None else _known_organ_ids()
    updated_skills = list(skills)
    raw_skills = eval_result.get("skills")
    if isinstance(raw_skills, list):
        parsed: list[SkillReflexEntry] = []
        for item in raw_skills:
            if not isinstance(item, Mapping):
                continue
            sid = str(item.get("skill_id") or "").strip()
            instr = str(item.get("micro_instruction") or "").strip()
            if not sid or not instr:
                continue
            raw_organs = item.get("backing_organs") or ()
            organs_t = (
                tuple(str(o) for o in raw_organs if str(o) in allowed_organs)
                if isinstance(raw_organs, (list, tuple))
                else ()
            )
            prio_raw = item.get("priority", 85)
            prio = int(prio_raw) if isinstance(prio_raw, (int, float)) and not isinstance(prio_raw, bool) else 85
            parsed.append(
                SkillReflexEntry(
                    skill_id=sid,
                    trigger_reason=str(item.get("trigger_reason") or "Refined by semantic evaluator."),
                    priority=prio,
                    micro_instruction=instr,
                    backing_organs=organs_t,
                    source="semantic_evaluator",
                )
            )
        if parsed:
            parsed.sort(key=lambda s: (-s.priority, s.skill_id))
            updated_skills = _apply_limit(parsed, max_skills)

    updated_squad = squad
    raw_sq = eval_result.get("recommended_squad")
    if isinstance(raw_sq, Mapping):
        roles_raw = raw_sq.get("roles") or ()
        roles_t = (
            tuple(str(r) for r in roles_raw if str(r).strip())
            if isinstance(roles_raw, (list, tuple))
            else ()
        )
        sq_name = str(raw_sq.get("name") or "").strip()
        if sq_name and roles_t:
            oids_raw = raw_sq.get("overlay_ids") or ()
            oids_t = (
                tuple(str(o) for o in oids_raw if str(o).strip())
                if isinstance(oids_raw, (list, tuple))
                else ()
            )
            updated_squad = SquadRecommendation(
                squad_id=str(raw_sq.get("squad_id") or "semantic-squad"),
                name=sq_name,
                origin=str(raw_sq.get("origin") or "emergent_blueprint"),
                domain=str(raw_sq.get("domain") or "general"),
                roles=roles_t,
                overlay_ids=oids_t,
                rationale=str(raw_sq.get("rationale") or "Refined by semantic evaluator."),
                activation_hint=str(raw_sq.get("activation_hint") or "fractalpus status"),
            )

    return tuple(updated_skills), updated_squad


def _apply_triage_signals_to_portal(
    signals: Mapping[str, Any],
    skills: tuple[SkillReflexEntry, ...],
    combos: list[PortalCombo],
    *,
    max_skills: int | None = None,
    max_combos: int | None = None,
) -> tuple[tuple[SkillReflexEntry, ...], list[PortalCombo], str]:
    """Boost skills & portal combos from Jev System-1 triage signals."""
    recommended = {str(cid) for cid in (signals.get("recommended_portal_combos") or ())}
    finding_codes = [str(c) for c in (signals.get("finding_codes") or ())]
    risk_tier = str(signals.get("risk_tier") or "low")
    requires_ui = bool(signals.get("requires_experiential_ui_check", False))
    requires_audit = bool(signals.get("requires_tdd_theater_audit", False))

    updated_combos: list[PortalCombo] = []
    for c in combos:
        if c.combo_id in recommended:
            boost = 0.14 if risk_tier in {"high", "critical"} else 0.08
            updated_combos.append(
                PortalCombo(
                    combo_id=c.combo_id,
                    title=c.title,
                    organs=c.organs,
                    live_organs=c.live_organs,
                    actuated_organs=c.actuated_organs,
                    missing_organs=c.missing_organs,
                    readiness=c.readiness,
                    synergy_score=round(min(0.99, c.synergy_score + boost), 4),
                    trajectory=c.trajectory,
                    domain_fit=c.domain_fit,
                    why_impossible_alone=c.why_impossible_alone,
                    first_action_command=c.first_action_command,
                    activation_steps=c.activation_steps,
                    source="jev_triage_reflex",
                    rationale=f"{c.rationale}; boosted by jev_triage_reflex (risk={risk_tier})",
                )
            )
        else:
            updated_combos.append(c)
    updated_combos.sort(key=lambda c: (-c.synergy_score, c.combo_id))
    updated_combos = _apply_limit(updated_combos, max_combos)

    extra_skills: list[SkillReflexEntry] = []
    if finding_codes or risk_tier in {"high", "critical"}:
        codes_label = ",".join(finding_codes[:3]) if finding_codes else risk_tier
        extra_skills.append(
            SkillReflexEntry(
                skill_id="jev-triage-reflex",
                trigger_reason=f"System-1 triage flagged {codes_label} (risk={risk_tier}).",
                priority=98 if risk_tier == "critical" else 93,
                micro_instruction="Address triage findings and run targeted verification before shipping.",
                backing_organs=("hosted_jev", "patch_tournament"),
                source="jev_triage_reflex",
            )
        )
    if requires_ui or requires_audit:
        extra_skills.append(
            SkillReflexEntry(
                skill_id="experiential-ui-oracle",
                trigger_reason="Changed surface requires synthetic/local-only CUL + eval_firewall TDD_THEATER check.",
                priority=96 if requires_ui else 90,
                micro_instruction="Route UI/runtime checks through CulSessionPool.run_experiential_tdd_theater_check (Hard Privacy Rail).",
                backing_organs=("ghost_hands_browser", "patch_tournament"),
                source="jev_triage_reflex",
            )
        )

    dedup: dict[str, SkillReflexEntry] = {}
    for entry in sorted([*extra_skills, *skills], key=lambda e: (-e.priority, e.skill_id)):
        if entry.skill_id not in dedup:
            dedup[entry.skill_id] = entry
    merged_skills = tuple(_apply_limit(list(dedup.values()), max_skills))
    return merged_skills, updated_combos, "jev_triage_reflex"


def select_autonomic_skill_reflexes(
    repo_root: str | Path = ".",
    task_context: str | Mapping[str, Any] = "",
    organ_graph: OrganGraph | Mapping[str, Any] | None = None,
    evaluator: Callable[..., Any] | None = None,
    *,
    ops_dir: str | Path | None = None,
    max_skills: int | None = None,
    max_combos: int | None = None,
    max_chars: int = DEFAULT_REFLEX_CAPSULE_MAX_CHARS,
    triage_report: Mapping[str, Any] | Any | None = None,
    use_jev_triage: bool = False,
    experiential_check_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> AutonomicReflexCapsule:
    """Assemble a compact, leak-free AutonomicReflexCapsule (< 15ms warm path)."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    resolved_ops = _resolve_ops_dir(root, ops_dir).resolve()
    task_text = _goal_to_text(task_context)
    task_lower = task_text.lower()
    now = datetime.now(timezone.utc)

    if organ_graph is None:
        bundle = _get_cached_structural_state(root, resolved_ops)
        gd: dict[str, Any] = bundle["graph_dict"]
        all_findings: list[DormancyFinding] = bundle["findings"]
        active_squads = bundle["active_squads"]
        active_overlays = bundle["active_overlays"]
        persisted_squads_count = int(bundle["persisted_squads_count"])
        active_overlays_count = int(bundle["active_overlays_count"])
    else:
        gd = _as_graph_dict(organ_graph)
        all_findings = detect_dormant_portals(gd)
        spec_dir = resolved_ops / "specialization"
        squads_rows, _ = _read_jsonl_tail(spec_dir / "squads.jsonl")
        overlays_rows, _ = _read_jsonl_tail(spec_dir / "overlays.jsonl")
        active_squads = [r for r in squads_rows if _is_active_squad(r)]
        active_overlays = [r for r in overlays_rows if _is_active_overlay(r)]
        spec_node = _get_organ_dict(gd, "emergent_specialization")
        spec_ev = spec_node.get("evidence") if isinstance(spec_node.get("evidence"), Mapping) else {}
        persisted_squads_count = max(
            len(active_squads), int(spec_ev.get("active_squads_count") or 0)
        )
        active_overlays_count = max(
            len(active_overlays), int(spec_ev.get("active_overlays_count") or 0)
        )

    profile = gd.get("repo_profile") if isinstance(gd.get("repo_profile"), Mapping) else {}
    repo_stacks = tuple(str(s) for s in (profile.get("stacks") or ()))
    repo_name = str(gd.get("repo_name") or profile.get("repo_name") or root.name)

    combos = propose_portal_combos(
        gd,
        task_text,
        evaluator=None,
        max_combos=None
        if (triage_report is not None or use_jev_triage)
        else _normalize_limit(max_combos),
    )
    alerts = tuple(f for f in all_findings if f.severity in {"P0", "P1"})
    skills = _select_structural_skills(gd, all_findings, task_lower, max_skills)
    squad: SquadRecommendation | None = _recommend_squad(
        active_squads=active_squads,
        active_overlays=active_overlays,
        repo_stacks=repo_stacks,
        task_lower=task_lower,
    )

    evaluator_used = "structural_fast_path"
    mandatory_blocker: SkillReflexEntry | None = None
    if triage_report is not None or use_jev_triage:
        try:
            from fractalpus.jev_triage_reflex import (  # noqa: PLC0415
                build_portal_triage_signals,
                run_jev_triage_reflex,
            )

            eff_report = (
                triage_report
                if triage_report is not None
                else run_jev_triage_reflex(repo_root=root, offline=True)
            )
            signals = build_portal_triage_signals(eff_report)
            skills, combos, evaluator_used = _apply_triage_signals_to_portal(
                signals,
                skills,
                combos,
                max_skills=max_skills,
                max_combos=max_combos,
            )
            if experiential_check_fn is not None and (
                signals["requires_experiential_ui_check"]
                or signals["requires_tdd_theater_audit"]
            ):
                try:
                    oracle_res = experiential_check_fn(signals)
                    oracle_dict = oracle_res.to_dict() if hasattr(oracle_res, "to_dict") else (
                        dict(oracle_res) if isinstance(oracle_res, Mapping) else {}
                    )
                    verdict = str(oracle_dict.get("verdict") or "ORACLE_MISSING_VERDICT")
                except Exception as exc:
                    verdict = f"ORACLE_ERROR:{exc.__class__.__name__}"
                if verdict != "PASS":
                    mandatory_blocker = SkillReflexEntry(
                        skill_id="anti-tdd-theater-blocker",
                        trigger_reason=f"Experiential oracle returned {verdict}.",
                        priority=100,
                        micro_instruction="Resolve TDD_THEATER or Hard Privacy Rail violations before claiming green.",
                        backing_organs=("ghost_hands_browser",),
                        source="experiential_oracle",
                    )
                    skills = tuple(
                        _apply_limit(
                            [mandatory_blocker, *[s for s in skills if s.skill_id != mandatory_blocker.skill_id]],
                            max_skills,
                        )
                    )
        except Exception:
            pass

    if evaluator is not None and callable(evaluator):
        payload = {
            "task_context": task_context,
            "goal_context": task_context,
            "repo_profile": dict(profile),
            "organs": gd.get("organs", {}),
            "dormancy_findings": [f.to_dict() for f in all_findings],
            "candidate_combos": [c.to_dict() for c in combos],
            "active_skills": [s.to_dict() for s in skills],
            "recommended_squad": squad.to_dict() if squad is not None else None,
        }
        try:
            eval_result = evaluator(payload)
            if isinstance(eval_result, Mapping):
                evaluator_used = (
                    "hosted_jev"
                    if getattr(evaluator, "__name__", "") == "_jev_eval"
                    else "custom_evaluator"
                )
                skills, squad = _apply_reflex_evaluator(
                    eval_result,
                    skills,
                    squad,
                    max_skills,
                    valid_organ_ids=_known_organ_ids(gd),
                )
                if eval_result.get("rankings") or eval_result.get("combo_rankings") or eval_result.get("novel_combos"):
                    combos = _apply_combo_evaluator_result(combos, eval_result, gd)
                    combos.sort(key=lambda c: (-c.synergy_score, c.combo_id))
                    combos = _apply_limit(combos, max_combos)
            elif isinstance(eval_result, list):
                evaluator_used = "custom_evaluator"
                combos = _apply_combo_evaluator_result(combos, eval_result, gd)
                combos.sort(key=lambda c: (-c.synergy_score, c.combo_id))
                combos = _apply_limit(combos, max_combos)
        except Exception:
            evaluator_used = "structural_fast_path"

    # Reapply mandatory oracle blocker after semantic evaluation so evaluators cannot erase it.
    if mandatory_blocker is not None:
        skills = tuple(
            _apply_limit(
                [mandatory_blocker, *[s for s in skills if s.skill_id != mandatory_blocker.skill_id]],
                max_skills,
            )
        )

    hook_text = _render_hook_injection_text(
        repo_name=repo_name,
        skills=skills,
        combos=combos,
        dormancy_alerts=alerts,
        squad=squad,
        max_chars=max_chars,
        repo_root=root,
        ops_dir=resolved_ops,
    )
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return AutonomicReflexCapsule(
        schema_version=SCHEMA_VERSION,
        generated_utc=_format_utc(now) or "",
        repo_name=repo_name,
        latency_ms=latency_ms,
        evaluator_used=evaluator_used,
        active_skills=skills,
        portal_combos=tuple(combos),
        dormancy_alerts=alerts,
        recommended_squad=squad,
        persisted_squads_count=persisted_squads_count,
        active_overlays_count=active_overlays_count,
        hook_injection_text=hook_text,
    )


def compose_portal_with_triage_and_oracle(
    repo_root: str | Path = ".",
    task_context: str | Mapping[str, Any] = "",
    *,
    triage_report: Mapping[str, Any] | Any | None = None,
    files: Sequence[str | Path] | None = None,
    offline: bool = True,
    pool: Any | None = None,
    backend: str = "headless_browser_cdp",
    agent_id: str = "portal-oracle",
    probe_fn: Callable[..., dict[str, Any]] | None = None,
    probe_payload: dict[str, Any] | None = None,
    witness_fn: Callable[[Any], bool] | None = None,
    defect_mutant: Any = None,
    clean_impl: Any = None,
    manifest: Any = None,
    require_live_execution: bool = True,
    declared_all_pass: bool = False,
    force_experiential: bool = False,
    ops_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Compose portal reflexes from Jev System-1 triage and run CUL + eval_firewall oracle when triggered."""
    from fractalpus.jev_triage_reflex import (  # noqa: PLC0415
        build_portal_triage_signals,
        run_jev_triage_reflex,
    )

    root = Path(repo_root).resolve()
    eff_report = (
        triage_report
        if triage_report is not None
        else run_jev_triage_reflex(repo_root=root, files=files, offline=offline)
    )
    signals = build_portal_triage_signals(eff_report)
    oracle_receipt_dict: dict[str, Any] | None = None

    def _run_oracle(sig: Mapping[str, Any]) -> dict[str, Any]:
        nonlocal oracle_receipt_dict
        from fractalpus.cul_pool import CulSessionPool  # noqa: PLC0415

        owns_pool = pool is None
        active_pool = pool if pool is not None else CulSessionPool(
            kill_switch_path=root / ".ops" / "ghost_hands_kill_switch",
            telemetry_path=None,
            allow_simulated=False,
        )
        try:
            receipt = active_pool.run_experiential_tdd_theater_check(
                backend,
                agent_id,
                probe_fn,
                check_id="portal_experiential_check",
                surface="ui_runtime" if sig.get("requires_experiential_ui_check") else "runtime_contract",
                payload=probe_payload,
                witness_fn=witness_fn,
                defect_mutant=defect_mutant,
                clean_impl=clean_impl,
                manifest=manifest,
                require_live_execution=require_live_execution,
                declared_all_pass=declared_all_pass,
            )
            oracle_receipt_dict = receipt.to_dict()
            return oracle_receipt_dict
        except Exception as exc:
            is_privacy = isinstance(exc, ValueError) and "hard_privacy_rail_violation" in str(exc)
            oracle_receipt_dict = {
                "schema_version": "fractalpus.tdd_theater_oracle.v1",
                "verdict": "PRIVACY_VIOLATION" if is_privacy else "ORACLE_ERROR",
                "tdd_theater_detected": not is_privacy,
                "privacy_rail_ok": not is_privacy,
                "error_type": exc.__class__.__name__,
            }
            return oracle_receipt_dict
        finally:
            if owns_pool:
                active_pool.close()

    should_run_oracle = bool(
        force_experiential
        or signals["requires_experiential_ui_check"]
        or signals["requires_tdd_theater_audit"]
    )
    if should_run_oracle:
        _run_oracle(signals)
    reflex = select_autonomic_skill_reflexes(
        root,
        task_context,
        ops_dir=ops_dir,
        triage_report=eff_report,
        experiential_check_fn=(lambda _sig: oracle_receipt_dict) if should_run_oracle else None,
    )
    gate_passed = (not should_run_oracle) or (
        isinstance(oracle_receipt_dict, Mapping)
        and oracle_receipt_dict.get("verdict") == "PASS"
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "reflex_capsule": reflex.to_dict(),
        "triage_signals": signals,
        "oracle_receipt": oracle_receipt_dict,
        "gate_passed": gate_passed,
    }


# ---------------------------------------------------------------------------
# Human-readable formatter & CLI entrypoint
# ---------------------------------------------------------------------------


def format_portals_report(
    organ_graph: OrganGraph,
    findings: Sequence[DormancyFinding],
    combos: Sequence[PortalCombo],
    reflex: AutonomicReflexCapsule | None = None,
) -> str:
    """Format a compact, leak-free human-readable report."""
    s = organ_graph.summary
    lines: list[str] = [
        f"=== Think With Portals :: {organ_graph.repo_name} ({organ_graph.schema_version}) ===",
        (
            f"Organs: {s.get('total_organs', 0)} total | "
            f"{s.get('actuated_count', 0)} actuated | "
            f"{s.get('available_unexercised_count', 0)} available_unexercised | "
            f"{s.get('telemetry_only_count', 0)} telemetry_only | "
            f"{s.get('dormant_count', 0)} dormant | "
            f"{s.get('unavailable_count', 0)} unavailable "
            f"({s.get('discovery_ms', 0.0)} ms)"
        ),
        "",
        "Organs:",
    ]
    for oid, node in organ_graph.organs.items():
        age = f"{node.receipt_age_hours:.1f}h" if node.receipt_age_hours is not None else "-"
        cost = f"${node.cost_usd_est:.4f}" if node.cost_usd_est is not None else "-"
        lines.append(
            f"  - {oid:<26} {node.status:<22} receipts={node.receipt_count:<4} age={age:<7} cost={cost}"
        )

    lines.append("")
    lines.append(f"Dormancy Findings ({len(findings)}):")
    if findings:
        for f in findings:
            lines.append(f"  [{f.severity}] {f.code} ({f.organ_id}): {f.title}")
            lines.append(f"       -> {f.activation_command}")
    else:
        lines.append("  (none)")

    lines.append("")
    lines.append(f"Portal Combos ({len(combos)}):")
    for c in combos:
        lines.append(
            f"  - {c.combo_id} [{c.readiness} | score={c.synergy_score:.2f} | {c.source}]: {c.title}"
        )
        lines.append(f"       organs={', '.join(c.organs)} | next: {c.first_action_command}")

    if reflex is not None:
        lines.append("")
        lines.append(
            f"Autonomic Reflex ({reflex.evaluator_used}, {reflex.latency_ms:.2f} ms):"
        )
        lines.append(reflex.hook_injection_text)

    return _sanitize_path_text("\n".join(lines))


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.portal_composer",
        description="Think With Portals: live organ graph, dormancy detector, combo synthesizer & skill reflex engine.",
    )
    parser.add_argument("--repo", default=".", help="Repository root path (default: .)")
    parser.add_argument("--ops-dir", default=None, help="Explicit .ops directory path")
    parser.add_argument("--goal", default="", help="Goal context for portal combo synthesis")
    parser.add_argument("--task", default="", help="Task context for autonomic skill reflex selection")
    parser.add_argument("--reflex", action="store_true", help="Emit autonomic skill reflex capsule")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")
    parser.add_argument("--max-combos", type=int, default=None, help="Maximum combos to return (default: unbounded)")
    parser.add_argument("--stale-hours", type=float, default=DEFAULT_STALE_HOURS, help="Staleness threshold in hours")
    parser.add_argument("--max-chars", type=int, default=DEFAULT_REFLEX_CAPSULE_MAX_CHARS, help="Max chars for hook_injection_text")
    parser.add_argument("--use-jev", action="store_true", help="Opt into hosted jev-1.16.0 semantic ranking if configured")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    evaluator = build_hosted_jev_evaluator() if args.use_jev else None
    graph = discover_live_organs(
        args.repo,
        args.ops_dir,
        stale_hours=args.stale_hours,
    )
    findings = detect_dormant_portals(graph)
    goal_or_task = args.goal or args.task

    if args.reflex:
        reflex = select_autonomic_skill_reflexes(
            args.repo,
            args.task or args.goal,
            organ_graph=graph,
            evaluator=evaluator,
            ops_dir=args.ops_dir,
            max_combos=_normalize_limit(args.max_combos),
            max_chars=args.max_chars,
        )
        if args.as_json:
            capsule_dict = reflex.to_dict()
            payload = {
                "schema_version": SCHEMA_VERSION,
                "reflex_capsule": capsule_dict,
                "organ_graph_summary": dict(graph.summary),
                "active_skills": capsule_dict["active_skills"],
                "portal_combos": capsule_dict["portal_combos"],
                "dormancy_alerts": capsule_dict["dormancy_alerts"],
                "recommended_squad": capsule_dict["recommended_squad"],
                "hook_injection_text": capsule_dict["hook_injection_text"],
                "latency_ms": capsule_dict["latency_ms"],
                "evaluator_used": capsule_dict["evaluator_used"],
            }
            sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(format_portals_report(graph, findings, list(reflex.portal_combos), reflex=reflex) + "\n")
        return 0

    combos = propose_portal_combos(
        graph,
        goal_or_task,
        evaluator=evaluator,
        max_combos=args.max_combos,
    )
    if args.as_json:
        payload = {
            "schema_version": SCHEMA_VERSION,
            "organ_graph": graph.to_dict(),
            "dormancy_findings": [f.to_dict() for f in findings],
            "portal_combos": [c.to_dict() for c in combos],
        }
        sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(format_portals_report(graph, findings, combos) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
