"""Behavioral verification for PEP 562 lazy imports in ``fractalpus.bus_cells``."""
from __future__ import annotations

import json
import subprocess
import sys
import time

import pytest


def test_cold_import_shared_does_not_load_heavy_organs() -> None:
    """Importing ``fractalpus.bus_cells._shared`` must NOT eagerly import heavy optional organs."""
    probe = (
        "import json, sys, time; "
        "t0 = time.perf_counter(); "
        "import fractalpus.bus_cells._shared; "
        "elapsed_ms = (time.perf_counter() - t0) * 1000.0; "
        "heavy = ["
        "'fractalpus.arena_v2', "
        "'fractalpus.stigmergic_bus_bridge', "
        "'fractalpus.anti_sandbag_auditor'"
        "]; "
        "loaded = [m for m in heavy if m in sys.modules]; "
        "print(json.dumps({'elapsed_ms': round(elapsed_ms, 2), 'loaded': loaded}))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    print(f"\n[perf] import fractalpus.bus_cells._shared: {data['elapsed_ms']:.2f} ms")
    assert data["loaded"] == [], f"Heavy organs were eagerly imported: {data['loaded']}"


def test_bus_help_wall_time_and_exit_zero() -> None:
    """``python -B -m fractalpus bus --help`` succeeds cleanly and prints measured wall-time."""
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", "bus", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    print(f"\n[perf] python -B -m fractalpus bus --help: {elapsed_ms:.2f} ms")
    assert proc.returncode == 0
    assert "usage:" in proc.stdout.lower() or "bus" in proc.stdout.lower()


def test_lazy_attribute_resolution_and_unknown_attr_raises() -> None:
    """Accessing lazy symbols through ``_shared`` and ``_deps`` resolves them; unknown names raise AttributeError."""
    from fractalpus.bus_cells import _deps, _shared

    assert _shared.StigmergicBusBridge is _deps.StigmergicBusBridge
    assert _deps.BudgetLedger is _shared.BudgetLedger
    assert _shared.config_loader is _deps.config_loader
    assert _shared.config_loader is not None
    assert callable(_shared.config_loader.load_config)
    assert isinstance(_shared.DEFAULT_MODELS_BY_LEVEL, dict)
    assert isinstance(_shared.DEFAULT_SNIPER_MAX_FILES, int)

    with pytest.raises(AttributeError):
        _ = _deps.__getattr__("definitely_not_a_real_bus_dep_symbol_xyz")
    with pytest.raises(AttributeError):
        _ = _shared.__getattr__("definitely_not_a_real_bus_shared_symbol_xyz")


def test_monkeypatch_compatibility_on_shared_and_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Monkeypatching either ``_deps`` or ``_shared`` is honored without stale shadowing."""
    from fractalpus.bus_cells import _deps, _shared

    sentinel_deps = object()
    monkeypatch.setattr(_deps, "StigmergicBusBridge", sentinel_deps, raising=False)
    assert _shared.StigmergicBusBridge is sentinel_deps

    sentinel_shared = object()
    monkeypatch.setattr(_shared, "StigmergicBusBridge", sentinel_shared, raising=False)
    assert _shared.StigmergicBusBridge is sentinel_shared
    assert _deps.StigmergicBusBridge is sentinel_deps


def test_degraded_organ_fallback_preserved_on_import_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """When an optional organ fails to import lazily, ``_deps`` records degradation and returns fallback values."""
    from fractalpus.bus_cells import _deps

    _deps.reset_degraded_organs()
    # Remove cached shift_capsule symbols from _deps.__dict__ if already loaded
    for sym in (
        "MAX_CAPSULE_CHARS",
        "ShiftCapsuleV1",
        "build_shift_capsule",
        "load_shift_capsule",
        "render_capsule_injection",
        "save_shift_capsule",
        "verify_shift_capsule",
    ):
        monkeypatch.delitem(_deps.__dict__, sym, raising=False)

    # Force fractalpus.shift_capsule import to fail via sys.modules sentinel
    monkeypatch.setitem(sys.modules, "fractalpus.shift_capsule", None)

    assert _deps.MAX_CAPSULE_CHARS == 2400
    assert _deps.ShiftCapsuleV1 is None
    organs = [row["organ"] for row in _deps.get_degraded_organs()]
    assert "shift_capsule" in organs


def test_all_bus_submodules_and_org_bus_import_cleanly() -> None:
    """Every ``fractalpus.bus_cells.*``, ``fractalpus.bus.*``, ``scripts.org_bus``, and ``bus retire --help`` imports cleanly."""
    probe = (
        "import importlib, json, pathlib\n"
        "root = pathlib.Path('fractalpus')\n"
        "errors = []\n"
        "imported = []\n"
        "for sub in ('bus_cells', 'bus'):\n"
        "    d = root / sub\n"
        "    if not d.is_dir(): continue\n"
        "    for p in sorted(d.glob('*.py')):\n"
        "        mod = f'fractalpus.{sub}' if p.name == '__init__.py' else f'fractalpus.{sub}.{p.stem}'\n"
        "        try:\n"
        "            importlib.import_module(mod)\n"
        "            imported.append(mod)\n"
        "        except Exception as exc:\n"
        "            errors.append({'module': mod, 'error': f'{type(exc).__name__}: {exc}'})\n"
        "try:\n"
        "    importlib.import_module('scripts.org_bus')\n"
        "    imported.append('scripts.org_bus')\n"
        "except Exception as exc:\n"
        "    errors.append({'module': 'scripts.org_bus', 'error': f'{type(exc).__name__}: {exc}'})\n"
        "print(json.dumps({'imported_count': len(imported), 'errors': errors}))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["imported_count"] > 0
    assert data["errors"] == [], f"Bus submodule import failures: {data['errors']}"

    retire_help = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", "bus", "retire", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert retire_help.returncode == 0
    assert "usage:" in retire_help.stdout.lower() or "retire" in retire_help.stdout.lower()
