"""Regression tests for v3.8.1 dogfood bugs:
1. Thread race in ``fractalpus.bus_cells`` lazy cell loading.
2. Stale ``capabilities_skew`` in ``doctor_caps_cell`` when a stale local
   ``fractalpus.egg-info`` shadows an installed ``site-packages/*.dist-info`` wheel.
"""
from __future__ import annotations

import importlib.metadata as ilm
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus import bus_cells
from fractalpus.commands.cli_cells import doctor_caps_cell


def test_bus_cells_concurrent_resolve_symbol_no_race() -> None:
    """16 threads concurrently resolving ``call_cs`` after unloading ``cs_transport_cell`` must never race."""
    num_threads = 16
    full_name = "fractalpus.bus_cells.cs_transport_cell"

    for _round in range(5):
        with bus_cells._CELL_LOCK:
            bus_cells._LOADED_CELLS.pop("cs_transport_cell", None)
            sys.modules.pop(full_name, None)

        barrier = threading.Barrier(num_threads)

        def _worker() -> object:
            barrier.wait(timeout=10)
            return bus_cells.resolve_symbol("call_cs")

        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            futures = [pool.submit(_worker) for _ in range(num_threads)]
            results = [f.result(timeout=15) for f in futures]

        assert len(results) == num_threads
        assert all(callable(fn) for fn in results)
        assert len({id(fn) for fn in results}) == 1


def test_doctor_caps_prefers_site_packages_dist_info_over_stale_egg_info(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale local ``fractalpus.egg-info`` (3.8.0) must not shadow ``site-packages/fractalpus-3.8.1.dist-info``."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    egg_info = repo_dir / "fractalpus.egg-info"
    egg_info.mkdir()
    (egg_info / "PKG-INFO").write_text(
        "Metadata-Version: 2.1\nName: fractalpus\nVersion: 3.8.0\n",
        encoding="utf-8",
    )

    site_packages = tmp_path / "venv" / "Lib" / "site-packages"
    dist_info = site_packages / "fractalpus-3.8.1.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: fractalpus\nVersion: 3.8.1\n",
        encoding="utf-8",
    )

    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    monkeypatch.setattr(doctor_caps_cell, "get_plugin_version", lambda _root: "3.8.1")
    monkeypatch.setattr(
        doctor_caps_cell,
        "_cli_attr",
        lambda name, default: (lambda _root: "3.8.1") if name == "get_plugin_version" else default,
    )

    # Put stale repo egg-info FIRST on sys.path and site-packages second, simulating CWD shadowing.
    fake_dists = [
        ilm.PathDistribution(egg_info),
        ilm.PathDistribution(dist_info),
    ]
    monkeypatch.setattr(doctor_caps_cell._ilm, "distributions", lambda: iter(fake_dists))
    monkeypatch.setattr(doctor_caps_cell._ilm, "version", lambda _name: "3.8.0")
    monkeypatch.chdir(repo_dir)
    monkeypatch.syspath_prepend(str(site_packages))
    monkeypatch.syspath_prepend(str(repo_dir))

    payload = doctor_caps_cell._collect_capabilities(repo_dir, plugin_root)
    assert payload["installed_version"]["wheel"] == "3.8.1"
    assert payload["installed_version"]["plugin"] == "3.8.1"
    assert payload["stale_checkout_detected"] is False


def test_doctor_caps_editable_egg_info_fallback_when_no_dist_info(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When only ``.egg-info`` exists (editable/dev install), fall back cleanly to ``_ilm.version``."""
    egg_info = tmp_path / "fractalpus.egg-info"
    egg_info.mkdir()
    (egg_info / "PKG-INFO").write_text(
        "Metadata-Version: 2.1\nName: fractalpus\nVersion: 3.8.1.dev0\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        doctor_caps_cell._ilm,
        "distributions",
        lambda: iter([ilm.PathDistribution(egg_info)]),
    )
    monkeypatch.setattr(doctor_caps_cell._ilm, "version", lambda _name: "3.8.1.dev0")

    assert doctor_caps_cell._resolve_installed_wheel_version() == "3.8.1.dev0"
