"""Discover and compose the six creative SmartScript domains by typed port."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from fractalpus.creative_packs.universal_pack_harness import (
    discover_universal_packs,
    run_universal_pack,
)

from ..pack_loader import PACK_MANIFEST_SUFFIX, get_packs_dir
from ..port_graph import infer_ports_for_pack

__all__ = [
    "CREATIVE_PACK_DOMAINS",
    "build_port_compatibility_graph",
    "discover_creative_packs",
    "resolve_entrypoint",
    "run_composed_chain",
    "run_creative_pack",
]

CREATIVE_PACK_DOMAINS = ("creative", "hands", "detective", "founder", "redteam", "life")


def discover_creative_packs(
    packs_root: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Read manifests keyed by domain-qualified ID, including from a custom packs directory."""
    root = get_packs_dir() if packs_root is None else Path(packs_root)
    packs = {}
    for domain in CREATIVE_PACK_DOMAINS:
        for path in sorted((root / domain).glob(f"*{PACK_MANIFEST_SUFFIX}")):
            manifest = json.loads(path.read_text(encoding="utf-8"))
            pack_id = manifest["id"]
            if pack_id in packs:
                raise ValueError(f"Duplicate creative pack ID {pack_id!r} in {path}")
            packs[pack_id] = manifest
    return packs


def build_port_compatibility_graph(
    packs_root: str | Path | None = None,
) -> dict[str, Any]:
    """Index exact runtime port types and join producers to distinct consumers."""
    packs = discover_creative_packs(packs_root)
    by_port: dict[str, dict[str, list[str]]] = {}
    for pack_id, manifest in packs.items():
        inputs, outputs, _ = infer_ports_for_pack(manifest)
        for role, ports in (("producers", outputs), ("consumers", inputs)):
            for spec in ports:
                index = by_port.setdefault(
                    spec.schema_type, {"producers": [], "consumers": []}
                )
                index[role].append(pack_id)

    edges = [
        {"from": producer, "to": consumer, "port": port}
        for port, index in by_port.items()
        for producer in index["producers"]
        for consumer in index["consumers"]
        if producer != consumer
    ]
    return {"packs": packs, "port_edges": edges, "by_port": by_port}


def _load_domain_module(domain: str) -> Any:
    """Import one of the six built-in creative pack domain modules."""
    if domain == "creative":
        from . import creative as creative_mod

        return creative_mod
    if domain == "detective":
        from . import detective as detective_mod

        return detective_mod
    if domain == "founder":
        from . import founder as founder_mod

        return founder_mod
    if domain == "hands":
        from . import hands as hands_mod

        return hands_mod
    if domain == "life":
        from . import life as life_mod

        return life_mod
    if domain == "redteam":
        from . import redteam as redteam_mod

        return redteam_mod
    raise ValueError(f"Unknown creative pack domain: {domain!r}")


def resolve_entrypoint(entrypoint: str) -> Callable[..., dict[str, Any]]:
    """Resolve a module:runner reference within the creative pack domains."""
    if (
        entrypoint
        == "fractalpus.creative_packs.universal_pack_harness:run_universal_pack"
    ):
        return run_universal_pack
    module, _, name = entrypoint.partition(":")
    domain_prefix = f"{__name__}."
    domain = module[len(domain_prefix) :] if module.startswith(domain_prefix) else ""
    if domain not in CREATIVE_PACK_DOMAINS or not name.startswith("run_"):
        raise ValueError(f"Invalid creative pack entrypoint: {entrypoint!r}")
    runner = getattr(_load_domain_module(domain), name, None)
    if not callable(runner):
        raise TypeError(f"Missing creative pack runner: {entrypoint!r}")
    return runner


def run_creative_pack(pack_id: str, **kwargs: Any) -> dict[str, Any]:
    """Execute a single pack and return its native result envelope."""
    packs = discover_creative_packs()
    if pack_id in packs:
        manifest = packs[pack_id]
        return resolve_entrypoint(manifest["entrypoint"])(**kwargs)
    universal_ids = {
        entry.get("pack_id")
        for entry in discover_universal_packs()
        if isinstance(entry, dict)
    }
    if pack_id in universal_ids:
        return run_universal_pack(pack_id, **kwargs)
    raise KeyError(pack_id)


def run_composed_chain(
    pack_ids: Sequence[str], repo_root: str | Path = ".", **kwargs: Any
) -> dict[str, Any]:
    """Run in order with accumulated ports, keeping the latest successful value per type.

    Route options to stages declaring them. Stop at the first failed result and
    retain its diagnostic envelope in stages without publishing its outputs.
    """
    if not pack_ids or isinstance(pack_ids, str):
        raise ValueError("Expected a non-empty sequence of pack IDs")
    packs = discover_creative_packs()
    ports = dict(kwargs.pop("upstream_ports", None) or {})
    plan = []
    unused = set(kwargs)
    for pack_id in pack_ids:
        manifest = packs[pack_id]
        properties = manifest["input_schema"]["properties"]
        options = {k: v for k, v in kwargs.items() if k in properties}
        unused.difference_update(options)
        plan.append((resolve_entrypoint(manifest["entrypoint"]), options))
    if unused:
        raise TypeError(f"Unknown chain options: {sorted(unused)}")

    stages = []
    for runner, options in plan:
        result = runner(repo_root=repo_root, upstream_ports=ports.copy(), **options)
        stages.append(result)
        if not result["ok"]:
            return {"ok": False, "stages": stages, "ports": ports}
        ports.update(result["ports"])
    return {"ok": True, "stages": stages, "ports": ports}
