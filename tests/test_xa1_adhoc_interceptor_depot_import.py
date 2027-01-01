"""Behavioral tests for decoupled smartscript_depot imports in adhoc_interceptor.py (#7354)."""

from __future__ import annotations

import builtins
import importlib
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import adhoc_interceptor

_CORE_HELPERS = (
    "_depot_load_manifest_from_file",
    "_DepotAlignmentVerdict",
    "_DepotConstitutionalVerdictV1",
    "_depot_canonical_json_dumps",
)
_DISTILL_HELPERS = (
    "_DepotTraceEventV1",
    "_depot_check_airlock",
    "_depot_compile_motif_to_manifest",
    "_depot_mine_repeated_motifs",
)


def _reload_with_blocked_imports(
    monkeypatch: pytest.MonkeyPatch,
    blocked_prefixes: tuple[str, ...],
) -> Any:
    """Reload ``adhoc_interceptor`` while blocking imports matching ``blocked_prefixes``."""
    real_import = builtins.__import__

    def _fake_import(name: str, globals_: Any = None, locals_: Any = None, fromlist: Any = (), level: int = 0) -> Any:
        if any(name == p or name.startswith(f"{p}.") for p in blocked_prefixes):
            raise ImportError(f"Simulated missing module: {name}")
        return real_import(name, globals_, locals_, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _fake_import)
    return importlib.reload(adhoc_interceptor)


def test_real_installed_smartscript_depot_binds_core_helpers() -> None:
    """With smartscript_depot installed, HAS_SMARTSCRIPT_DEPOT is True and core helpers are bound."""
    mod = importlib.reload(adhoc_interceptor)
    assert mod.HAS_SMARTSCRIPT_DEPOT is True
    assert isinstance(mod.SMARTSCRIPT_DEPOT_VERSION, str)
    assert len(mod.SMARTSCRIPT_DEPOT_VERSION) > 0
    for attr in _CORE_HELPERS:
        assert getattr(mod, attr) is not None, f"expected core helper {attr} to be bound"


def test_missing_frontier_distill_keeps_core_and_fails_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When smartscript_depot.frontier.distill is missing, core stays active and distill fails open."""
    mod = _reload_with_blocked_imports(monkeypatch, ("smartscript_depot.frontier.distill",))
    try:
        assert mod.HAS_SMARTSCRIPT_DEPOT is True
        assert isinstance(mod.SMARTSCRIPT_DEPOT_VERSION, str)
        assert len(mod.SMARTSCRIPT_DEPOT_VERSION) > 0
        for attr in _CORE_HELPERS:
            assert getattr(mod, attr) is not None, f"expected core helper {attr} to remain bound"
        for attr in _DISTILL_HELPERS:
            assert getattr(mod, attr) is None, f"expected distill helper {attr} to fall back to None"

        result = mod.distill_intercepted_trajectories(
            ["pytest -q", "pytest -q"],
            workflow_name="xa1_test_workflow",
            store_dir=tmp_path,
            min_support=2,
        )
        assert isinstance(result, dict)
    finally:
        monkeypatch.undo()
        importlib.reload(adhoc_interceptor)


def test_missing_entire_smartscript_depot_falls_back_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When smartscript_depot itself is missing, all depot helpers are None and flag is False."""
    mod = _reload_with_blocked_imports(monkeypatch, ("smartscript_depot",))
    try:
        assert mod.HAS_SMARTSCRIPT_DEPOT is False
        assert mod.SMARTSCRIPT_DEPOT_VERSION is None
        for attr in (*_CORE_HELPERS, *_DISTILL_HELPERS):
            assert getattr(mod, attr) is None, f"expected {attr} to be None when depot is absent"
    finally:
        monkeypatch.undo()
        importlib.reload(adhoc_interceptor)
