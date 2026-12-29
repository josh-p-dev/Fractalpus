"""Discover and compose the six creative SmartScript domains by typed port."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from importlib import import_module
from pathlib import Path
from typing import Any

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


def resolve_entrypoint(entrypoint: str) -> Callable[..., dict[str, Any]]:
    """Resolve a module:runner reference within the creative pack domains."""
    module, _, name = entrypoint.partition(":")
    if module not in {
        f"{__name__}.{domain}" for domain in CREATIVE_PACK_DOMAINS
    } or not name.startswith("run_"):
        raise ValueError(f"Invalid creative pack entrypoint: {entrypoint!r}")
    runner = getattr(import_module(module), name, None)
    if not callable(runner):
        raise TypeError(f"Missing creative pack runner: {entrypoint!r}")
    return runner


def run_creative_pack(pack_id: str, **kwargs: Any) -> dict[str, Any]:
    """Execute a single pack and return its native result envelope."""
    manifest = discover_creative_packs()[pack_id]
    return resolve_entrypoint(manifest["entrypoint"])(**kwargs)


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
