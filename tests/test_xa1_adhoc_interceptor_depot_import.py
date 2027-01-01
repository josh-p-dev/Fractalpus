"""Behavioral tests for decoupled smartscript_depot imports in adhoc_interceptor.py (#7354)."""

from __future__ import annotations

import builtins
import importlib
import sys
import types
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


def _install_fake_depot_core(monkeypatch: pytest.MonkeyPatch, version: str = "0.7.0") -> None:
    """Install minimal fake smartscript_depot core modules into sys.modules."""
    pkg = types.ModuleType("smartscript_depot")
    pkg.__version__ = version  # type: ignore[attr-defined]
    core = types.ModuleType("smartscript_depot.core")
    registry = types.ModuleType("smartscript_depot.core.registry")
    verdicts = types.ModuleType("smartscript_depot.core.verdicts")

    class _FakeAlignmentVerdict:
        VIOLATION = "violation"
        ALIGNED = "aligned"

    class _FakeConstitutionalVerdictV1:
        def __init__(self, **kwargs: Any) -> None:
            self._data = dict(kwargs)

        def to_dict(self) -> dict[str, Any]:
            return dict(self._data)

    registry.load_manifest_from_file = lambda path: None  # type: ignore[attr-defined]
    verdicts.AlignmentVerdict = _FakeAlignmentVerdict  # type: ignore[attr-defined]
    verdicts.ConstitutionalVerdictV1 = _FakeConstitutionalVerdictV1  # type: ignore[attr-defined]
    verdicts.canonical_json_dumps = lambda obj: "{}"  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "smartscript_depot", pkg)
    monkeypatch.setitem(sys.modules, "smartscript_depot.core", core)
    monkeypatch.setitem(sys.modules, "smartscript_depot.core.registry", registry)
    monkeypatch.setitem(sys.modules, "smartscript_depot.core.verdicts", verdicts)


def test_real_installed_smartscript_depot_binds_core_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With smartscript_depot core present, HAS_SMARTSCRIPT_DEPOT is True and core helpers are bound."""
    _install_fake_depot_core(monkeypatch, version="0.7.0")
    mod = importlib.reload(adhoc_interceptor)
    try:
        assert mod.HAS_SMARTSCRIPT_DEPOT is True
        assert isinstance(mod.SMARTSCRIPT_DEPOT_VERSION, str)
        assert len(mod.SMARTSCRIPT_DEPOT_VERSION) > 0
        for attr in _CORE_HELPERS:
            assert getattr(mod, attr) is not None, f"expected core helper {attr} to be bound"
    finally:
        monkeypatch.undo()
        importlib.reload(adhoc_interceptor)


def test_missing_frontier_distill_keeps_core_and_fails_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When smartscript_depot.frontier.distill is missing, core stays active and distill fails open."""
    _install_fake_depot_core(monkeypatch, version="0.7.0")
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
