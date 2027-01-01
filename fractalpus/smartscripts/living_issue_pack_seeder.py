"""Non-clobbering Living GitHub Memory pack seeder & issue-template stamper.

Pure Python 3.10+ stdlib plus Fractalpus atomic FS helpers.
Materializes the four ``living-issue-*`` SmartScript packs into a repo's
``.ops/smartscripts/`` store (preferring ``Smartscript-Depot`` adapters via
lazy import and failing open to bundled fallback packs offline) and stamps
``.github/ISSUE_TEMPLATE/*.yml`` without clobbering user customizations.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import find_plugin_root
from fractalpus.fs_atomic import atomic_write_bytes, atomic_write_json

LIVING_ISSUE_SMARTSCRIPT_IDS: tuple[str, ...] = (
    "living-issue-author",
    "living-issue-auditor",
    "living-issue-memory-sync",
    "living-issue-context-packer",
)

LIVING_ISSUE_TEMPLATE_FILES: tuple[str, ...] = (
    "epic.yml",
    "sub_issue.yml",
    "decision.yml",
    "config.yml",
)

__all__ = [
    "LIVING_ISSUE_SMARTSCRIPT_IDS",
    "LIVING_ISSUE_TEMPLATE_FILES",
    "materialize_living_issue_packs",
    "stamp_living_issue_templates",
]


def _default_packs_dir() -> Path:
    return find_plugin_root() / "smartscripts" / "packs" / "living_issue"


def _default_templates_dir() -> Path:
    return find_plugin_root() / "templates" / "github" / "ISSUE_TEMPLATE"


def _try_load_from_ssdepot(skill_id: str) -> dict[str, Any] | None:
    """Attempt to resolve *skill_id* via ``fractalpus.bridges.ssdepot_v040_adapter``.

    Uses 100%-lazy imports and fails open to ``None`` when ``smartscript-depot``
    is absent, offline, or does not contain *skill_id*.
    """
    try:
        from fractalpus.bridges.ssdepot_v040_adapter import (
            get_depot_symbols,
            is_depot_available,
        )

        if not is_depot_available():
            return None
        symbols = get_depot_symbols()
        registry_cls = symbols.get("PackRegistry")
        if registry_cls is not None:
            registry = registry_cls()
            for method_name in ("get_manifest", "get", "load"):
                method = getattr(registry, method_name, None)
                if callable(method):
                    candidate = method(skill_id)
                    if isinstance(candidate, Mapping):
                        return dict(candidate)
    except Exception:  # noqa: BLE001
        return None
    return None


def _load_pack_from_dir(packs_dir: Path, skill_id: str) -> dict[str, Any] | None:
    """Load ``<packs_dir>/<skill_id>.smartscript.json`` when present and valid."""
    pack_path = packs_dir / f"{skill_id}.smartscript.json"
    if not pack_path.is_file():
        return None
    try:
        raw = json.loads(pack_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    return dict(raw) if isinstance(raw, Mapping) else None


def _normalize_manifest(skill_id: str, payload: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
    """Ensure required indexable fields exist without discarding pack metadata."""
    manifest = dict(payload)
    manifest["skill_id"] = str(manifest.get("skill_id") or skill_id)
    manifest.setdefault("workflow_name", skill_id.replace("-", " ").title())
    manifest.setdefault("enabled", True)
    raw_version = manifest.get("version", 1)
    if type(raw_version) is int and raw_version >= 1:
        active_version = raw_version
    elif isinstance(raw_version, str) and raw_version.isdigit() and int(raw_version) >= 1:
        active_version = int(raw_version)
    else:
        active_version = 1
    manifest["version"] = active_version
    return manifest, active_version


def materialize_living_issue_packs(
    store_dir: Path | str,
    *,
    fallback_packs_dir: Path | str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Atomically materialize ``living-issue-*`` packs into *store_dir*.

    Prefers optional ``Smartscript-Depot`` adapters and fails open to bundled
    ``smartscripts/packs/living_issue/*.smartscript.json`` files offline.
    Handles missing pack directories gracefully without raising.
    """
    resolved_store = Path(store_dir)
    resolved_fallback = (
        Path(fallback_packs_dir)
        if fallback_packs_dir is not None
        else _default_packs_dir()
    )

    seeded: list[str] = []
    skipped: list[str] = []
    missing: list[str] = []
    sources_used: set[str] = set()

    for skill_id in LIVING_ISSUE_SMARTSCRIPT_IDS:
        entry_dir = resolved_store / skill_id
        manifest_path = entry_dir / "manifest.json"
        active_path = entry_dir / "active.json"
        if not overwrite and manifest_path.is_file() and active_path.is_file():
            skipped.append(skill_id)
            continue

        payload: dict[str, Any] | None = None
        pack_source = ""
        depot_payload = _try_load_from_ssdepot(skill_id)
        if depot_payload is not None:
            payload = depot_payload
            pack_source = "ssdepot"
        elif resolved_fallback.is_dir():
            fallback_payload = _load_pack_from_dir(resolved_fallback, skill_id)
            if fallback_payload is not None:
                payload = fallback_payload
                pack_source = "bundled_fallback"

        if payload is None:
            missing.append(skill_id)
            continue

        manifest, active_version = _normalize_manifest(skill_id, payload)
        active_doc = {
            "active_version": active_version,
            "health_state": "healthy",
            "source": pack_source,
        }
        atomic_write_json(manifest_path, manifest)
        atomic_write_json(active_path, active_doc)
        seeded.append(skill_id)
        sources_used.add(pack_source)

    if len(sources_used) == 1:
        source = next(iter(sources_used))
    elif len(sources_used) > 1:
        source = "mixed"
    else:
        source = "none"

    return {
        "ok": True,
        "source": source,
        "store_dir": str(resolved_store),
        "fallback_packs_dir": str(resolved_fallback),
        "seeded": seeded,
        "skipped": skipped,
        "missing": missing,
    }


def stamp_living_issue_templates(
    repo_dir: Path | str,
    templates_dir: Path | str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Idempotently copy Living GitHub Memory issue templates into *repo_dir*.

    Copies only missing files unless ``force=True`` so customized downstream
    templates are never clobbered. Returns an honest receipt dict even when
    *templates_dir* does not yet exist.
    """
    target_root = Path(repo_dir) / ".github" / "ISSUE_TEMPLATE"
    src_root = (
        Path(templates_dir)
        if templates_dir is not None
        else _default_templates_dir()
    )

    if not src_root.is_dir():
        return {
            "ok": True,
            "source_dir": str(src_root),
            "target_dir": str(target_root),
            "stamped": [],
            "skipped": [],
            "missing": list(LIVING_ISSUE_TEMPLATE_FILES),
            "reason": "templates_dir_missing",
        }

    available_files = {
        child.name: child
        for child in sorted(src_root.iterdir(), key=lambda p: p.name)
        if child.is_file() and child.suffix.lower() in {".yml", ".yaml"}
    }
    stamped: list[str] = []
    skipped: list[str] = []
    missing = [name for name in LIVING_ISSUE_TEMPLATE_FILES if name not in available_files]

    for filename, src_path in available_files.items():
        dst_path = target_root / filename
        if dst_path.is_file() and not force:
            skipped.append(filename)
            continue
        atomic_write_bytes(dst_path, src_path.read_bytes())
        stamped.append(filename)

    return {
        "ok": True,
        "source_dir": str(src_root),
        "target_dir": str(target_root),
        "stamped": stamped,
        "skipped": skipped,
        "missing": missing,
    }
