"""Behavioral tests for cold-import laziness in ``doctor_caps_cell`` (#4257)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from fractalpus.commands.cli_cells import doctor_caps_cell
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs

_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_doctor_caps_cell_cold_import_skips_heavy_metadata_and_zipfile() -> None:
    """Importing ``doctor_caps_cell`` in a fresh interpreter must not load ``importlib.metadata`` or ``zipfile``."""
    code = (
        "import json, sys, time\n"
        "t0 = time.perf_counter()\n"
        "import fractalpus.commands.cli_cells.doctor_caps_cell\n"
        "dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)\n"
        "print(json.dumps({\n"
        "    'cold_import_ms': dt_ms,\n"
        "    'has_importlib_metadata': 'importlib.metadata' in sys.modules,\n"
        "    'has_zipfile': 'zipfile' in sys.modules,\n"
        "}))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(_REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=env,
        **headless_subprocess_kwargs(),
    )
    assert proc.returncode == 0, f"subprocess failed: {proc.stderr}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["has_importlib_metadata"] is False
    assert payload["has_zipfile"] is False


def test_resolve_installed_wheel_version_returns_string() -> None:
    """Calling ``_resolve_installed_wheel_version()`` lazily resolves the version cleanly."""
    ver = doctor_caps_cell._resolve_installed_wheel_version()
    assert isinstance(ver, str)


def test_monkeypatching_ilm_attribute_is_honored(monkeypatch) -> None:
    """Both ``monkeypatch.setattr(doctor_caps_cell, '_ilm', ...)`` and ``doctor_caps_cell._ilm`` access work."""
    fake_dist = SimpleNamespace(
        version="9.8.7",
        _path="/site-packages/fractalpus-9.8.7.dist-info",
    )
    fake_ilm = SimpleNamespace(
        distribution=lambda _name: fake_dist,
        distributions=lambda: [fake_dist],
        version=lambda _name: "9.8.7",
    )
    monkeypatch.setattr(doctor_caps_cell, "_ilm", fake_ilm, raising=False)
    assert doctor_caps_cell._resolve_installed_wheel_version() == "9.8.7"


def test_getattr_ilm_exposes_real_importlib_metadata() -> None:
    """PEP 562 ``__getattr__('_ilm')`` returns ``importlib.metadata`` for legacy monkeypatchers."""
    import importlib.metadata as real_ilm

    assert doctor_caps_cell._ilm is real_ilm
