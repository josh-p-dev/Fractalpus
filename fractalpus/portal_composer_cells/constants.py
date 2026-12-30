from __future__ import annotations

import importlib
import re
import sys
import threading
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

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
        return importlib.import_module("fractalpus.smartscripts.auto_composer")
    except Exception:  # noqa: BLE001 - fail-open optional organ discovery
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
    except Exception:  # noqa: BLE001 - fail-open optional catalog discovery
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
            ids.update(str(k) for k in organs_map if str(k).strip())
    if not ids or repo_root is not None:
        for node in _discover_auto_composer_catalog(repo_root):
            nid = str(getattr(node, "id", "") or "").strip()
            if nid:
                ids.add(nid)
    return ids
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
    "gh_cli",
    "gh_daemon",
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


def _facade_attr(name: str, default: Any) -> Any:
    """Return a monkeypatched attribute from ``fractalpus.portal_composer`` if present."""
    mod = sys.modules.get("fractalpus.portal_composer")
    if mod is None:
        try:
            mod = importlib.import_module("fractalpus.portal_composer")
        except Exception:  # noqa: BLE001 - fail-open during partial import
            return default
    if hasattr(mod, name):
        return getattr(mod, name)
    return default
