"""Zero-dependency loader for declarative ``smartscripts/packs/**/*.smartscript.json``.

Pure Python 3.10+ stdlib. Auto-discovers declarative SmartScript pack manifests
from either a repository checkout (``<repo>/smartscripts/packs``) or an
installed wheel's ``share/fractalpus/smartscripts/packs`` data directory.
"""

from __future__ import annotations

import copy
import importlib.metadata
import json
import site
import sys
import sysconfig
from pathlib import Path
from typing import Any

__all__ = [
    "PACK_MANIFEST_SUFFIX",
    "clear_pack_cache",
    "discover_declarative_packs",
    "get_packs_dir",
    "load_declarative_pack",
    "load_declarative_packs_in_category",
]

PACK_MANIFEST_SUFFIX = ".smartscript.json"

_CACHE: dict[Path, dict[str, Any]] = {}


def _candidate_packs_dirs() -> tuple[Path, ...]:
    candidates: list[Path] = []

    try:
        data_path = sysconfig.get_path("data")
    except Exception:
        data_path = None
    if data_path:
        candidates.append(Path(data_path) / "share" / "fractalpus" / "smartscripts" / "packs")

    try:
        dist_path = importlib.metadata.distribution("fractalpus").locate_file(
            "share/fractalpus/smartscripts/packs"
        )
        candidates.append(Path(str(dist_path)))
    except Exception:
        pass

    # Bundled wheel fallback inside fractalpus/_plugin_root/smartscripts/packs.
    candidates.append(Path(__file__).resolve().parents[1] / "_plugin_root" / "smartscripts" / "packs")

    # Repo checkout and Python prefix fallbacks.
    candidates.extend(
        [
            Path(__file__).resolve().parents[2] / "smartscripts" / "packs",
            Path(sys.prefix) / "share" / "fractalpus" / "smartscripts" / "packs",
            Path(sys.base_prefix) / "share" / "fractalpus" / "smartscripts" / "packs",
        ]
    )
    try:
        userbase = site.getuserbase()
    except Exception:
        userbase = ""
    if userbase:
        candidates.append(Path(userbase) / "share" / "fractalpus" / "smartscripts" / "packs")

    deduped: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate not in seen:
            seen.add(candidate)
            deduped.append(candidate)
    return tuple(deduped)


def get_packs_dir() -> Path:
    """Return the first existing declarative ``smartscripts/packs`` directory."""
    candidates = _candidate_packs_dirs()
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError(
        "Could not locate smartscripts/packs directory in any candidate path: "
        + ", ".join(str(p) for p in candidates)
    )


def _read_json_cached(path: Path) -> dict[str, Any]:
    resolved = path.resolve()
    cached = _CACHE.get(resolved)
    if cached is not None:
        return cached
    data = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Declarative SmartScript manifest must be a JSON object: {resolved}")
    _CACHE[resolved] = data
    return data


def _manifest_id(path: Path) -> str:
    data = _read_json_cached(path)
    raw_id = data.get("id") or data.get("skill_id")
    if isinstance(raw_id, str) and raw_id.strip():
        return raw_id.strip()
    name = path.name
    if name.endswith(PACK_MANIFEST_SUFFIX):
        return name[: -len(PACK_MANIFEST_SUFFIX)]
    return path.stem


def clear_pack_cache() -> None:
    """Clear the in-process parsed manifest cache."""
    _CACHE.clear()


def discover_declarative_packs(category: str | None = None) -> dict[str, Path]:
    """Auto-discover ``*.smartscript.json`` pack manifests.

    When *category* is provided (e.g. ``"fleet"``, ``"ops"``, ``"stack"``),
    only manifests directly inside ``smartscripts/packs/<category>/`` are
    returned. Otherwise all manifests recursively under ``smartscripts/packs/``
    are discovered.
    """
    base = get_packs_dir()
    if category is not None:
        target = base / category
        if not target.is_dir():
            return {}
        paths = sorted(target.glob(f"*{PACK_MANIFEST_SUFFIX}"))
    else:
        paths = sorted(base.rglob(f"*{PACK_MANIFEST_SUFFIX}"))
    discovered: dict[str, Path] = {}
    for path in paths:
        if not path.is_file():
            continue
        discovered[_manifest_id(path)] = path
    return discovered


def load_declarative_pack(pack_id: str, *, category: str | None = None) -> dict[str, Any]:
    """Load and return a deep copy of a single declarative pack manifest."""
    discovered = discover_declarative_packs(category=category)
    path = discovered.get(pack_id)
    if path is None:
        scope = f"category={category!r}" if category is not None else "all categories"
        raise KeyError(f"Unknown declarative SmartScript pack {pack_id!r} in {scope}")
    return copy.deepcopy(_read_json_cached(path))


def load_declarative_packs_in_category(category: str) -> dict[str, dict[str, Any]]:
    """Load deep copies of all declarative pack manifests in *category*."""
    discovered = discover_declarative_packs(category=category)
    return {
        pack_id: copy.deepcopy(_read_json_cached(path))
        for pack_id, path in discovered.items()
    }
