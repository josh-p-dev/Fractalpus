"""Shared helpers for cellular CLI command modules."""

from __future__ import annotations

import importlib
from types import ModuleType


def get_cli_module() -> ModuleType:
    """Lazily return ``scripts.fractalpus_cli`` to avoid circular imports
    and preserve monkeypatchability on module attributes (e.g. ``subprocess``,
    ``find_plugin_root``, ``urllib``).
    """
    return importlib.import_module("scripts.fractalpus_cli")
