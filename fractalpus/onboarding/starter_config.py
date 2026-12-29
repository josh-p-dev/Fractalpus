"""Minimal starter ``.ops/fractalpus.json`` generator (pure stdlib).

Emits a compact, human-readable starter config with exactly 5 top-level keys
(``schema_version``, ``org_name``, ``models``, ``topology``, ``github``) under
30 rendered lines so new repositories stay clean and rely on plugin defaults
for advanced subsystems.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

STARTER_CONFIG_TOP_LEVEL_KEYS: tuple[str, ...] = (
    "schema_version",
    "org_name",
    "models",
    "topology",
    "github",
)

_DEFAULT_MODELS: dict[str, str] = {
    "l0": "gemini-4-neon-xhigh",
    "l1": "gemini-helium-high",
    "l2": "gemini-helium-medium",
    "l3": "gemini-helium-medium",
    "worker": "gemini-helium-low",
}

_DEFAULT_TOPOLOGY: dict[str, Any] = {
    "enforce_topology_hook": True,
    "l2_enforce_mode": "strict",
    "max_parallel_l1": None,
    "max_parallel_l2_per_l1": None,
    "max_parallel_l3_per_l2": None,
}


def build_starter_config(
    *,
    org_name: str = "Fractalpus",
    github_repo: str = "",
    schema_version: str = "1.0",
    models: Mapping[str, str] | None = None,
    topology: Mapping[str, Any] | None = None,
    enforce_issue_binding: bool = True,
) -> dict[str, Any]:
    """Build a minimal starter config dict with exactly 5 top-level keys."""
    resolved_models = dict(_DEFAULT_MODELS)
    if models:
        for key, value in models.items():
            resolved_models[str(key)] = str(value)

    resolved_topology = dict(_DEFAULT_TOPOLOGY)
    if topology:
        for key, value in topology.items():
            resolved_topology[str(key)] = value

    return {
        "schema_version": str(schema_version),
        "org_name": str(org_name),
        "models": resolved_models,
        "topology": resolved_topology,
        "github": {
            "repo": str(github_repo),
            "enforce_issue_binding": bool(enforce_issue_binding),
        },
    }


def render_starter_config(
    *,
    org_name: str = "Fractalpus",
    github_repo: str = "",
    schema_version: str = "1.0",
    models: Mapping[str, str] | None = None,
    topology: Mapping[str, Any] | None = None,
    enforce_issue_binding: bool = True,
) -> str:
    """Render deterministic, compact (<30 lines) JSON for ``.ops/fractalpus.json``."""
    cfg = build_starter_config(
        org_name=org_name,
        github_repo=github_repo,
        schema_version=schema_version,
        models=models,
        topology=topology,
        enforce_issue_binding=enforce_issue_binding,
    )
    return json.dumps(cfg, indent=2) + "\n"


def write_starter_config(
    target_path: Path | str,
    *,
    overwrite: bool = False,
    org_name: str = "Fractalpus",
    github_repo: str = "",
    schema_version: str = "1.0",
    models: Mapping[str, str] | None = None,
    topology: Mapping[str, Any] | None = None,
    enforce_issue_binding: bool = True,
) -> Path:
    """Write the rendered starter config to ``target_path`` and return it."""
    path = Path(target_path)
    if path.exists() and not overwrite:
        raise FileExistsError(f"Starter config already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = render_starter_config(
        org_name=org_name,
        github_repo=github_repo,
        schema_version=schema_version,
        models=models,
        topology=topology,
        enforce_issue_binding=enforce_issue_binding,
    )
    path.write_text(rendered, encoding="utf-8")
    return path


__all__ = [
    "STARTER_CONFIG_TOP_LEVEL_KEYS",
    "build_starter_config",
    "render_starter_config",
    "write_starter_config",
]
