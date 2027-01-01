"""4-tier read-only inbound waterfall for Smartscript-Depot library packs.

Hard safety invariant:
    Strictly READ-ONLY inbound discovery & materialization.
    NEVER calls ``pack_sync_v21.sync_packs_v21()`` (outbound consent wall).
    ZERO top-level hard dependency on ``smartscript_depot``.
"""

from __future__ import annotations

import importlib
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.depot.inbound_auto_refresh import (
    InboundRefreshConfig,
    refresh_inbound_depot,
)
from fractalpus.fs_atomic import atomic_write_bytes, atomic_write_json

BASELINE_DEPOT_URIS: tuple[str, ...] = (
    "depot://library/living-issue-author",
    "depot://library/living-issue-auditor",
    "depot://library/living-issue-memory-sync",
    "depot://library/living-issue-context-packer",
    "depot://library/ci-failure-triage",
    "depot://hunter/three_gear_review_seal",
    "depot://hunter/three_gear_shift_pulse",
    "depot://meta/smartscript-composer",
    "depot://org/blind-council",
    "depot://meta/do",
)

_CONSENT_SUFFIXES: tuple[str, ...] = (
    ".smartscript.consent.json",
    ".consent.json",
    ".smartscript.consent",
    ".consent",
)
_SMARTSCRIPT_SUFFIX = ".smartscript.json"
_LOG = logging.getLogger(__name__)

__all__ = [
    "BASELINE_DEPOT_URIS",
    "discover_depot_library_packs",
    "format_depot_uri_hints",
    "is_consent_pack_path",
    "is_smartscript_pack_path",
    "materialize_depot_library_packs",
]


def is_consent_pack_path(path_or_name: str | Path) -> bool:
    """Return True if *path_or_name* is a consent sidecar JSON file."""
    low = str(path_or_name or "").strip().lower()
    return any(low.endswith(suffix) for suffix in _CONSENT_SUFFIXES)


def is_smartscript_pack_path(path_or_name: str | Path) -> bool:
    """Return True strictly for ``*.smartscript.json`` files excluding consent sidecars."""
    low = str(path_or_name or "").strip().lower()
    if is_consent_pack_path(low):
        return False
    return low.endswith(_SMARTSCRIPT_SUFFIX)


def _default_cache_dir() -> Path:
    return Path.home() / ".fractalpus" / "depot" / "cache"


def _default_bundled_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "smartscripts" / "packs" / "living_issue"


def _safe_pack_filename(entry: Mapping[str, Any]) -> str:
    raw_path = entry.get("path")
    if raw_path:
        name = Path(str(raw_path)).name
        if is_smartscript_pack_path(name):
            return name
    raw_uri = str(entry.get("uri") or "").strip()
    if raw_uri.startswith("depot://"):
        slug = raw_uri.rsplit("/", 1)[-1].strip()
    else:
        slug = str(entry.get("id") or "pack").strip().replace("/", "-")
    slug = slug.removesuffix(".smartscript.consent.json").removesuffix(".consent.json")
    slug = slug.removesuffix(_SMARTSCRIPT_SUFFIX).removesuffix(".json")
    safe = "".join(ch if (ch.isalnum() or ch in "._-") else "-" for ch in slug).strip("._-")
    return f"{safe or 'pack'}{_SMARTSCRIPT_SUFFIX}"


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _scan_tier1_registry(
    *,
    namespace: str,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Tier 1: Dynamic import of ``smartscript_depot.core.registry.PackRegistry``."""
    try:
        reg_mod = importlib.import_module("smartscript_depot.core.registry")
    except (ImportError, ModuleNotFoundError):
        return [], False, "package_not_installed"

    pack_registry_cls = getattr(reg_mod, "PackRegistry", None)
    if pack_registry_cls is None:
        return [], False, "registry_symbol_missing"

    try:
        registry = pack_registry_cls()
        raw_packs = registry.list_packs()
    except Exception as exc:  # noqa: BLE001 - fail-open waterfall tier
        return [], True, f"tier1_error:{type(exc).__name__}"

    if not isinstance(raw_packs, list):
        return [], True, "tier1_invalid_listing"

    packs: list[dict[str, Any]] = []
    seen_uris: set[str] = set()
    target_ns = str(namespace or "library").strip().lower()
    for item in raw_packs:
        if not isinstance(item, Mapping):
            continue
        item_ns = str(item.get("namespace") or "").strip().lower()
        if item_ns != target_ns:
            continue
        raw_path = str(item.get("path") or "").strip()
        raw_uri = str(item.get("uri") or "").strip()
        if raw_path:
            if not is_smartscript_pack_path(raw_path) or is_consent_pack_path(raw_uri):
                continue
        elif is_consent_pack_path(raw_uri):
            continue
        if not raw_uri and raw_path:
            stem = Path(raw_path).name.removesuffix(_SMARTSCRIPT_SUFFIX)
            raw_uri = f"depot://{target_ns}/{stem}"
        if not raw_uri or raw_uri in seen_uris:
            continue
        seen_uris.add(raw_uri)
        packs.append(
            {
                "namespace": item_ns,
                "uri": raw_uri,
                "id": str(item.get("id") or raw_uri.removeprefix("depot://")),
                "version": str(item.get("version") or "0.0.0"),
                "ability": str(item.get("ability") or ""),
                "path": raw_path,
                "source_tier": 1,
            }
        )

    if not packs:
        return [], True, "no_library_packs"
    return packs, True, None


def _scan_tier2_inbound_cache(
    *,
    namespace: str,
    cache_dir: Path,
    refresh_manifest_url: str | None = None,
    fetcher: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
) -> list[dict[str, Any]]:
    """Tier 2: Read-only inbound auto-refresh cache (GET/HEAD, ETag 304, SHA-256)."""
    if refresh_manifest_url:
        try:
            cfg = InboundRefreshConfig(
                manifest_url=refresh_manifest_url,
                cache_dir=cache_dir,
                method="GET",
            )
            refresh_inbound_depot(cfg, fetcher=fetcher)
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            _LOG.debug("inbound depot refresh skipped (offline/fail-soft): %s", exc)

    if not cache_dir.is_dir():
        return []

    target_ns = str(namespace or "library").strip().lower()
    packs: list[dict[str, Any]] = []
    seen_uris: set[str] = set()

    # Scan DepotStore-layout cached records under <cache_dir>/packs/*/record.json
    packs_root = cache_dir / "packs"
    if packs_root.is_dir():
        for rec_path in sorted(packs_root.glob("*/record.json")):
            record = _read_json_dict(rec_path)
            if not record:
                continue
            meta = record.get("metadata")
            meta_d = meta if isinstance(meta, Mapping) else {}
            item_ns = str(meta_d.get("namespace") or "").strip().lower()
            if item_ns and item_ns != target_ns:
                continue
            pack_id = str(record.get("pack_id") or meta_d.get("name") or "").strip()
            name = str(meta_d.get("name") or pack_id.split("/")[-1]).strip()
            if is_consent_pack_path(pack_id) or is_consent_pack_path(name):
                continue
            payload_path = Path(str(record.get("payload_path") or rec_path.parent / "payload.bin"))
            if not payload_path.is_file():
                continue
            if is_consent_pack_path(payload_path):
                continue
            payload_dict = _read_json_dict(payload_path)
            if payload_dict is None:
                continue
            ns_val = item_ns or target_ns
            slug = name.removesuffix(_SMARTSCRIPT_SUFFIX).removesuffix(".json")
            uri = str(meta_d.get("uri") or f"depot://{ns_val}/{slug}").strip()
            if is_consent_pack_path(uri) or uri in seen_uris:
                continue
            seen_uris.add(uri)
            packs.append(
                {
                    "namespace": ns_val,
                    "uri": uri,
                    "id": str(payload_dict.get("id") or pack_id or f"{ns_val}/{slug}"),
                    "version": str(payload_dict.get("version") or meta_d.get("version") or "0.0.0"),
                    "ability": str(payload_dict.get("ability") or ""),
                    "path": str(payload_path),
                    "source_tier": 2,
                    "sha256": str(record.get("sha256") or ""),
                }
            )

    # Also support direct *.smartscript.json files placed under cache_dir
    for direct_path in sorted(cache_dir.rglob(f"*{_SMARTSCRIPT_SUFFIX}")):
        if not direct_path.is_file() or is_consent_pack_path(direct_path):
            continue
        data = _read_json_dict(direct_path)
        if data is None:
            continue
        slug = direct_path.name.removesuffix(_SMARTSCRIPT_SUFFIX)
        uri = f"depot://{target_ns}/{slug}"
        if uri in seen_uris:
            continue
        seen_uris.add(uri)
        packs.append(
            {
                "namespace": target_ns,
                "uri": uri,
                "id": str(data.get("id") or f"{target_ns}/{slug}"),
                "version": str(data.get("version") or "0.0.0"),
                "ability": str(data.get("ability") or ""),
                "path": str(direct_path),
                "source_tier": 2,
            }
        )

    return packs


def _scan_tier3_bundled_dir(
    *,
    namespace: str,
    bundled_dir: Path,
) -> list[dict[str, Any]]:
    """Tier 3: Direct JSON scan of bundled offline fallback packs."""
    if not bundled_dir.is_dir():
        return []
    target_ns = str(namespace or "library").strip().lower()
    packs: list[dict[str, Any]] = []
    seen_uris: set[str] = set()
    for path in sorted(bundled_dir.glob(f"*{_SMARTSCRIPT_SUFFIX}")):
        if not path.is_file() or is_consent_pack_path(path):
            continue
        data = _read_json_dict(path)
        if data is None:
            continue
        slug = path.name.removesuffix(_SMARTSCRIPT_SUFFIX)
        uri = f"depot://{target_ns}/{slug}"
        if uri in seen_uris:
            continue
        seen_uris.add(uri)
        packs.append(
            {
                "namespace": target_ns,
                "uri": uri,
                "id": str(data.get("id") or f"{target_ns}/{slug}"),
                "version": str(data.get("version") or "0.0.0"),
                "ability": str(data.get("ability") or ""),
                "path": str(path),
                "source_tier": 3,
            }
        )
    return packs


def _tier4_baseline_packs() -> list[dict[str, Any]]:
    """Tier 4: Baseline static URI list so hints never break in sterile environments."""
    packs: list[dict[str, Any]] = []
    for uri in BASELINE_DEPOT_URIS:
        rem = uri.removeprefix("depot://")
        ns, _, _name = rem.partition("/")
        packs.append(
            {
                "namespace": ns,
                "uri": uri,
                "id": rem,
                "version": "baseline",
                "ability": "",
                "path": "",
                "source_tier": 4,
            }
        )
    return packs


def discover_depot_library_packs(
    *,
    namespace: str = "library",
    cache_dir: Path | str | None = None,
    bundled_dir: Path | str | None = None,
    refresh_manifest_url: str | None = None,
    fetcher: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
) -> dict[str, Any]:
    """Discover Smartscript-Depot library packs via the 4-tier read-only waterfall."""
    t1_packs, depot_available, fallback_reason = _scan_tier1_registry(namespace=namespace)
    if t1_packs:
        return {
            "packs": t1_packs,
            "uris": [p["uri"] for p in t1_packs],
            "tier_used": 1,
            "depot_available": depot_available,
            "fallback_reason": None,
        }

    eff_cache = Path(cache_dir) if cache_dir is not None else _default_cache_dir()
    t2_packs = _scan_tier2_inbound_cache(
        namespace=namespace,
        cache_dir=eff_cache,
        refresh_manifest_url=refresh_manifest_url,
        fetcher=fetcher,
    )
    if t2_packs:
        return {
            "packs": t2_packs,
            "uris": [p["uri"] for p in t2_packs],
            "tier_used": 2,
            "depot_available": depot_available,
            "fallback_reason": fallback_reason,
        }

    eff_bundled = Path(bundled_dir) if bundled_dir is not None else _default_bundled_dir()
    t3_packs = _scan_tier3_bundled_dir(namespace=namespace, bundled_dir=eff_bundled)
    if t3_packs:
        return {
            "packs": t3_packs,
            "uris": [p["uri"] for p in t3_packs],
            "tier_used": 3,
            "depot_available": depot_available,
            "fallback_reason": fallback_reason,
        }

    t4_packs = _tier4_baseline_packs()
    return {
        "packs": t4_packs,
        "uris": [p["uri"] for p in t4_packs],
        "tier_used": 4,
        "depot_available": depot_available,
        "fallback_reason": fallback_reason,
    }


def materialize_depot_library_packs(
    store_dir: Path | str,
    *,
    packs: Sequence[Mapping[str, Any]] | None = None,
    namespace: str = "library",
    cache_dir: Path | str | None = None,
    bundled_dir: Path | str | None = None,
    refresh_manifest_url: str | None = None,
    fetcher: Callable[..., tuple[int, dict[str, str], bytes]] | None = None,
) -> dict[str, Any]:
    """Atomically materialize discovered ``*.smartscript.json`` packs into *store_dir*.

    Strictly skips ``*.consent.json`` and ``*.smartscript.consent.json`` files.
    """
    target_dir = Path(store_dir)
    if packs is None:
        discovery = discover_depot_library_packs(
            namespace=namespace,
            cache_dir=cache_dir,
            bundled_dir=bundled_dir,
            refresh_manifest_url=refresh_manifest_url,
            fetcher=fetcher,
        )
        source_packs: Sequence[Mapping[str, Any]] = discovery["packs"]
        tier_used = discovery["tier_used"]
        depot_available = discovery["depot_available"]
        fallback_reason = discovery["fallback_reason"]
    else:
        source_packs = packs
        tier_used = 0
        depot_available = True
        fallback_reason = None

    written: list[str] = []
    skipped: list[str] = []

    for entry in source_packs:
        if not isinstance(entry, Mapping):
            continue
        raw_path = str(entry.get("path") or "").strip()
        raw_uri = str(entry.get("uri") or "").strip()
        if (raw_path and is_consent_pack_path(raw_path)) or is_consent_pack_path(raw_uri):
            skipped.append(raw_path or raw_uri)
            continue

        filename = _safe_pack_filename(entry)
        if not is_smartscript_pack_path(filename):
            skipped.append(filename)
            continue
        dst = target_dir / filename

        payload_obj = entry.get("payload")
        if isinstance(payload_obj, Mapping):
            atomic_write_json(dst, dict(payload_obj))
            written.append(str(dst))
            continue

        if raw_path:
            src = Path(raw_path)
            if not src.is_file():
                skipped.append(raw_path)
                continue
            try:
                raw_bytes = src.read_bytes()
            except OSError:
                skipped.append(raw_path)
                continue
            atomic_write_bytes(dst, raw_bytes)
            written.append(str(dst))
            continue

        skipped.append(raw_uri or filename)

    return {
        "store_dir": str(target_dir),
        "written": written,
        "skipped": skipped,
        "tier_used": tier_used,
        "depot_available": depot_available,
        "fallback_reason": fallback_reason,
    }


def format_depot_uri_hints(
    *,
    max_uris: int = 12,
    cache_dir: Path | str | None = None,
    bundled_dir: Path | str | None = None,
) -> str:
    """Return a dynamic formatted ``depot: ...`` URI hints line (fail-open)."""
    try:
        discovery = discover_depot_library_packs(
            namespace="library",
            cache_dir=cache_dir,
            bundled_dir=bundled_dir,
        )
        discovered_uris = [
            str(u).strip()
            for u in discovery.get("uris", ())
            if str(u).strip().startswith("depot://") and not is_consent_pack_path(str(u))
        ]
    except Exception:  # noqa: BLE001 - fail-open hint formatting
        discovered_uris = []

    ordered: list[str] = []
    seen: set[str] = set()
    for uri in (*discovered_uris, *BASELINE_DEPOT_URIS):
        if uri not in seen:
            seen.add(uri)
            ordered.append(uri)

    if max_uris > 0:
        ordered = ordered[:max_uris]
    return f"depot: {', '.join(ordered)}"
