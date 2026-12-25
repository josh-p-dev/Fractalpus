"""Regression tests for installed-wheel ``_plugin_root/scripts`` resolution.

Verifies on a real simulated wheel filesystem layout (zero mocks, isolated
subprocess with ``PYTHONPATH`` pointing ONLY at the simulated ``site-packages``)
that wheel-loaded modules resolve ``scripts/`` under
``fractalpus/_plugin_root/scripts`` when no sibling ``site-packages/scripts``
exists, while keeping package-dir anchors pointed at ``site-packages/fractalpus``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _build_simulated_wheel_site_packages(tmp_path: Path) -> Path:
    """Create a real simulated wheel ``site-packages/`` layout without ``site-packages/scripts``."""
    site_packages = tmp_path / "site-packages"
    pkg_dir = site_packages / "fractalpus"
    plugin_root = pkg_dir / "_plugin_root"
    bundled_scripts = plugin_root / "scripts"
    bundled_scripts.mkdir(parents=True)

    # Marker required by fractalpus._paths._has_full_plugin_markers.
    (plugin_root / "fractalpus.config.json").write_text('{"schema_version": "1.0"}\n', encoding="utf-8")

    # Real package files copied verbatim from checkout.
    shutil.copy2(REPO_ROOT / "fractalpus" / "_paths.py", pkg_dir / "_paths.py")
    shutil.copy2(REPO_ROOT / "fractalpus" / "disk_guard.py", pkg_dir / "disk_guard.py")
    (pkg_dir / "__init__.py").write_text(
        "from ._paths import get_plugin_root, get_scripts_dir\n",
        encoding="utf-8",
    )

    # Copy the real cellular modules under test.
    for rel in (
        "bus_cells/_deps.py",
        "vitals/common.py",
        "rsi_propose_cells/_common.py",
        "graveyard_cells/_constants.py",
    ):
        dst = pkg_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "fractalpus" / rel, dst)
        init_file = dst.parent / "__init__.py"
        if not init_file.exists():
            init_file.write_text("", encoding="utf-8")

    # Copy real _sibling_loader.py plus minimal standalone sibling modules in _plugin_root/scripts/.
    shutil.copy2(REPO_ROOT / "scripts" / "_sibling_loader.py", bundled_scripts / "_sibling_loader.py")
    for sibling_name in (
        "config_loader.py",
        "pcp_engine.py",
        "gh_board.py",
        "graveyard_graph.py",
        "org_bus_supervisor.py",
        "ci_router.py",
        "summary_emitter.py",
    ):
        (bundled_scripts / sibling_name).write_text(
            f'"""Minimal wheel-layout sentinel module for {sibling_name}."""\n'
            f'ORIGIN = "{sibling_name}"\n',
            encoding="utf-8",
        )

    # Guarantee there is NO sibling site-packages/scripts directory.
    assert not (site_packages / "scripts").exists()
    return site_packages


def test_simulated_wheel_plugin_root_scripts_resolution(tmp_path: Path) -> None:
    site_packages = _build_simulated_wheel_site_packages(tmp_path)
    empty_cwd = tmp_path / "empty_cwd"
    empty_cwd.mkdir()

    env = os.environ.copy()
    env.pop("FRACTALPUS_ROOT", None)
    env.pop("PLUGIN_ROOT", None)
    env["PYTHONPATH"] = str(site_packages)

    probe = "\n".join(
        [
            "import json, sys",
            f"sys.path.insert(0, {str(site_packages)!r})",
            "import fractalpus._paths as paths",
            "import fractalpus.bus_cells._deps as bus_deps",
            "import fractalpus.vitals.common as vitals_common",
            "import fractalpus.rsi_propose_cells._common as rsi_common",
            "import fractalpus.graveyard_cells._constants as graveyard_constants",
            "print(json.dumps({",
            "    'plugin_root': str(paths.get_plugin_root().resolve()),",
            "    'bus_repo_root': str(bus_deps._REPO_ROOT.resolve()),",
            "    'bus_scripts_dir': str(bus_deps._SCRIPTS_DIR.resolve()),",
            "    'bus_config_loader_file': bus_deps.config_loader.__file__,",
            "    'bus_disk_guard_file': getattr(bus_deps._disk_guard, '__file__', ''),",
            "    'vitals_repo_root': str(vitals_common.REPO_ROOT.resolve()),",
            "    'vitals_scripts_dir': str(vitals_common.SCRIPTS_DIR.resolve()),",
            "    'vitals_pkg_dir': str(vitals_common.FRACTALPUS_PKG_DIR.resolve()),",
            "    'rsi_scripts_dir': str(rsi_common._SCRIPTS_DIR.resolve()),",
            "    'graveyard_scripts_dir': str(graveyard_constants._THIS_DIR.resolve()),",
            "    'graveyard_config_loader_file': graveyard_constants.config_loader.__file__,",
            "}))",
        ]
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-S", "-c", probe],
        cwd=str(empty_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])

    expected_pkg_dir = (site_packages / "fractalpus").resolve()
    expected_plugin_root = (expected_pkg_dir / "_plugin_root").resolve()
    expected_scripts_dir = (expected_plugin_root / "scripts").resolve()

    assert Path(data["plugin_root"]) == expected_plugin_root
    assert Path(data["bus_repo_root"]) == expected_plugin_root
    assert Path(data["bus_scripts_dir"]) == expected_scripts_dir
    assert Path(data["bus_config_loader_file"]).resolve() == expected_scripts_dir / "config_loader.py"
    assert Path(data["bus_disk_guard_file"]).resolve() == expected_pkg_dir / "disk_guard.py"
    assert Path(data["vitals_repo_root"]) == expected_plugin_root
    assert Path(data["vitals_scripts_dir"]) == expected_scripts_dir
    assert Path(data["vitals_pkg_dir"]) == expected_pkg_dir
    assert Path(data["rsi_scripts_dir"]) == expected_scripts_dir
    assert Path(data["graveyard_scripts_dir"]) == expected_scripts_dir
    assert Path(data["graveyard_config_loader_file"]).resolve() == expected_scripts_dir / "config_loader.py"


def test_simulated_wheel_fallback_without_paths_import(tmp_path: Path) -> None:
    """Ensure fallback resolution works even when ``fractalpus._paths`` is unavailable."""
    site_packages = _build_simulated_wheel_site_packages(tmp_path)
    (site_packages / "fractalpus" / "_paths.py").unlink()
    empty_cwd = tmp_path / "empty_cwd_no_paths"
    empty_cwd.mkdir()

    env = os.environ.copy()
    env.pop("FRACTALPUS_ROOT", None)
    env.pop("PLUGIN_ROOT", None)
    env["PYTHONPATH"] = str(site_packages)

    probe = "\n".join(
        [
            "import importlib, importlib.util, json, pathlib, sys",
            f"sp = pathlib.Path({str(site_packages)!r})",
            "sys.path.insert(0, str(sp))",
            "sys.modules['fractalpus._paths'] = None",
            "try:",
            "    importlib.import_module('fractalpus._paths')",
            "except ModuleNotFoundError:",
            "    pass",
            "else:",
            "    raise AssertionError('fractalpus._paths must raise ModuleNotFoundError in fallback probe')",
            "def load_mod(name, path):",
            "    spec = importlib.util.spec_from_file_location(name, path)",
            "    mod = importlib.util.module_from_spec(spec)",
            "    spec.loader.exec_module(mod)",
            "    return mod",
            "bd = load_mod('_test_bd', sp / 'fractalpus' / 'bus_cells' / '_deps.py')",
            "vc = load_mod('_test_vc', sp / 'fractalpus' / 'vitals' / 'common.py')",
            "gc = load_mod('_test_gc', sp / 'fractalpus' / 'graveyard_cells' / '_constants.py')",
            "print(json.dumps({",
            "    'bus_scripts_dir': str(bd._SCRIPTS_DIR.resolve()),",
            "    'bus_disk_guard_file': getattr(bd._disk_guard, '__file__', ''),",
            "    'vitals_scripts_dir': str(vc.SCRIPTS_DIR.resolve()),",
            "    'vitals_pkg_dir': str(vc.FRACTALPUS_PKG_DIR.resolve()),",
            "    'graveyard_scripts_dir': str(gc._THIS_DIR.resolve()),",
            "    'graveyard_config_loader_file': gc.config_loader.__file__,",
            "}))",
        ]
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-S", "-c", probe],
        cwd=str(empty_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    data = json.loads(proc.stdout.strip().splitlines()[-1])

    expected_pkg_dir = (site_packages / "fractalpus").resolve()
    expected_scripts_dir = (expected_pkg_dir / "_plugin_root" / "scripts").resolve()

    assert Path(data["bus_scripts_dir"]) == expected_scripts_dir
    assert Path(data["bus_disk_guard_file"]).resolve() == expected_pkg_dir / "disk_guard.py"
    assert Path(data["vitals_scripts_dir"]) == expected_scripts_dir
    assert Path(data["vitals_pkg_dir"]) == expected_pkg_dir
    assert Path(data["graveyard_scripts_dir"]) == expected_scripts_dir
    assert Path(data["graveyard_config_loader_file"]).resolve() == expected_scripts_dir / "config_loader.py"
