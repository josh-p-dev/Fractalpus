"""Zero-dependency loader for declarative ``smartscripts/packs/**/*.smartscript.json``.

Pure Python 3.10+ stdlib. Auto-discovers declarative SmartScript pack manifests
from either a repository checkout (``<repo>/smartscripts/packs``) or an
installed wheel's ``share/fractalpus/smartscripts/packs`` data directory.
"""

from __future__ import annotations

import copy
import importlib.metadata
import json
import logging
import site
import sys
import sysconfig
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "PACK_MANIFEST_SUFFIX",
    "clear_pack_cache",
    "discover_declarative_packs",
    "get_packs_dir",
    "get_packs_provenance",
    "load_declarative_pack",
    "load_declarative_packs_in_category",
]

PACK_MANIFEST_SUFFIX = ".smartscript.json"

_CACHE: dict[Path, dict[str, Any]] = {}


def _candidate_packs_entries() -> tuple[tuple[Path, str], ...]:
    """Return ``(candidate_path, source_tag)`` tuples in precedence order.

    Precedence:
    1. ``repo_checkout``: ``<repo>/smartscripts/packs`` (prevents stale editable/global wheel shadowing).
    2. ``plugin_root``: bundled ``fractalpus/_plugin_root/smartscripts/packs``.
    3. ``wheel_data``: ``sysconfig`` data dir, distribution metadata, ``sys.prefix``,
       ``sys.base_prefix``, and ``site.getuserbase()``.
    """
    entries: list[tuple[Path, str]] = [
        (Path(__file__).resolve().parents[2] / "smartscripts" / "packs", "repo_checkout"),
        (
            Path(__file__).resolve().parents[1] / "_plugin_root" / "smartscripts" / "packs",
            "plugin_root",
        ),
    ]

    try:
        data_path = sysconfig.get_path("data")
    except (OSError, KeyError, ValueError, RuntimeError):
        data_path = None
    if data_path:
        entries.append(
            (Path(data_path) / "share" / "fractalpus" / "smartscripts" / "packs", "wheel_data")
        )

    try:
        dist_path = importlib.metadata.distribution("fractalpus").locate_file(
            "share/fractalpus/smartscripts/packs"
        )
        entries.append((Path(str(dist_path)), "wheel_data"))
    except (importlib.metadata.PackageNotFoundError, OSError, ValueError, RuntimeError) as exc:
        logger.debug("Skipping importlib.metadata packs lookup: %s", exc)

    entries.extend(
        [
            (Path(sys.prefix) / "share" / "fractalpus" / "smartscripts" / "packs", "wheel_data"),
            (Path(sys.base_prefix) / "share" / "fractalpus" / "smartscripts" / "packs", "wheel_data"),
        ]
    )
    try:
        userbase = site.getuserbase()
    except (OSError, RuntimeError, AttributeError):
        userbase = ""
    if userbase:
        entries.append(
            (Path(userbase) / "share" / "fractalpus" / "smartscripts" / "packs", "wheel_data")
        )

    deduped: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for candidate, source in entries:
        if candidate not in seen:
            seen.add(candidate)
            deduped.append((candidate, source))
    return tuple(deduped)


def _candidate_packs_dirs() -> tuple[Path, ...]:
    return tuple(path for path, _source in _candidate_packs_entries())


def get_packs_provenance() -> dict[str, Any]:
    """Return the active ``smartscripts/packs`` directory and its source provenance."""
    entries = _candidate_packs_entries()
    for candidate, source in entries:
        if candidate.is_dir():
            return {"packs_dir": str(candidate), "source": source}
    raise FileNotFoundError(
        "Could not locate smartscripts/packs directory in any candidate path: "
        + ", ".join(str(p) for p, _src in entries)
    )


def get_packs_dir() -> Path:
    """Return the first existing declarative ``smartscripts/packs`` directory."""
    return Path(get_packs_provenance()["packs_dir"])


def _read_json_cached(path: Path) -> dict[str, Any]:
    resolved = path.resolve()
    cached = _CACHE.get(resolved)
    if cached is not None:
        return cached
    data = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"Declarative SmartScript manifest must be a JSON object: {resolved}")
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
