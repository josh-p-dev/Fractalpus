#!/usr/bin/env python3
"""Shared pure-stdlib argparse helper for Fractalpus quality-gate scripts.

Provides a minimal, non-invasive contract shared across:
- ``scripts/anti_theater_guard.py``
- ``scripts/check_organ_wiring.py``
- ``scripts/anti_app_overfit_gate.py``
- ``scripts/no_cul_gate.py``
- ``scripts/check_public_hygiene.py``

Exports:
- ``add_common_gate_args(parser)``: adds ``--repo-root`` (alias ``--repo``),
  ``--json``, and ``--changed-files <path...>`` (``nargs="+"``), guarding
  against duplicate argparse option registration.
- ``resolve_target_files(args, default_files)``: returns the scoped file list
  when ``--changed-files`` is provided, otherwise ``default_files``.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Sequence
from typing import Any


def _registered_options(parser: argparse.ArgumentParser) -> set[str]:
    """Return all option strings already registered on ``parser``."""
    return set(getattr(parser, "_option_string_actions", {}).keys())


def _flatten_paths(raw: Any) -> list[str]:
    """Flatten ``nargs='+'`` (optionally repeatable or comma-separated) path args."""
    if not raw:
        return []
    result: list[str] = []
    items: Iterable[Any] = [raw] if isinstance(raw, str) else raw
    for item in items:
        if isinstance(item, str):
            for part in item.split(","):
                stripped = part.strip()
                if stripped:
                    result.append(stripped)
        elif isinstance(item, Iterable):
            result.extend(_flatten_paths(item))
    return result


def add_common_gate_args(
    parser: argparse.ArgumentParser,
    *,
    default_repo_root: Any = ".",
    repo_root_type: Any = None,
    repo_root_dest: str = "repo_root",
    json_dest: str = "json",
    changed_files_action: str | None = None,
) -> argparse.ArgumentParser:
    """Register common quality-gate CLI flags without duplicating existing options.

    Adds:
    - ``--repo-root`` (with alias ``--repo``)
    - ``--json``
    - ``--changed-files <path...>`` (``nargs="+"``)
    """
    existing = _registered_options(parser)

    if "--repo-root" not in existing and "--repo" not in existing:
        kwargs: dict[str, Any] = {
            "dest": repo_root_dest,
            "default": default_repo_root,
            "help": "Repository root path to scan.",
        }
        if repo_root_type is not None:
            kwargs["type"] = repo_root_type
        parser.add_argument("--repo-root", "--repo", **kwargs)

    if "--json" not in existing:
        parser.add_argument(
            "--json",
            dest=json_dest,
            action="store_true",
            help="Emit structured JSON report to stdout.",
        )

    if "--changed-files" not in existing:
        cf_kwargs: dict[str, Any] = {
            "nargs": "+",
            "default": None,
            "help": "Scan only the specified file path(s) for incremental mode.",
        }
        if changed_files_action is not None:
            cf_kwargs["action"] = changed_files_action
        parser.add_argument("--changed-files", **cf_kwargs)

    return parser


def resolve_target_files(
    args: argparse.Namespace,
    default_files: Sequence[str],
) -> list[str]:
    """Return scoped ``--changed-files`` list when provided, else ``default_files``."""
    raw = getattr(args, "changed_files", None)
    if raw is not None:
        return _flatten_paths(raw)
    return list(default_files)
