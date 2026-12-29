"""Unit tests for wheel-safe ``smartscripts/packs`` loading and lazy imports (#3820)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fractalpus import _build_backend
from fractalpus.smartscripts import pack_loader

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_build_backend_includes_smartscripts_packs_and_constitution() -> None:
    assert "smartscripts" in _build_backend.ROOT_DIRS
    collected = {rel for rel, _ in _build_backend._iter_plugin_files(REPO_ROOT)}
    assert "smartscripts/packs/fleet/ci-unblock.smartscript.json" in collected
    assert "smartscripts/constitution/amend.smartscript.json" in collected


def test_candidate_packs_dirs_order_and_dedup(monkeypatch, tmp_path: Path) -> None:
    data_root = tmp_path / "sysconfig_data"
    dist_packs = tmp_path / "dist_packs"

    class _FakeDist:
        def locate_file(self, rel: str) -> Path:
            assert rel == "share/fractalpus/smartscripts/packs"
            return dist_packs

    monkeypatch.setattr(pack_loader.sysconfig, "get_path", lambda name: str(data_root) if name == "data" else None)
    monkeypatch.setattr(pack_loader.importlib.metadata, "distribution", lambda _name: _FakeDist())

    candidates = pack_loader._candidate_packs_dirs()
    expected_repo = Path(pack_loader.__file__).resolve().parents[2] / "smartscripts" / "packs"
    expected_bundled = Path(pack_loader.__file__).resolve().parents[1] / "_plugin_root" / "smartscripts" / "packs"
    assert candidates[0] == expected_repo
    assert candidates[1] == expected_bundled
    assert candidates[2] == data_root / "share" / "fractalpus" / "smartscripts" / "packs"
    assert candidates[3] == dist_packs
    assert len(candidates) == len(set(candidates))


def test_candidate_packs_dirs_handles_metadata_errors(monkeypatch) -> None:
    def _boom(_name: str):
        raise RuntimeError("metadata unavailable")

    monkeypatch.setattr(pack_loader.sysconfig, "get_path", lambda _name: None)
    monkeypatch.setattr(pack_loader.importlib.metadata, "distribution", _boom)

    candidates = pack_loader._candidate_packs_dirs()
    expected_repo = Path(pack_loader.__file__).resolve().parents[2] / "smartscripts" / "packs"
    expected_bundled = Path(pack_loader.__file__).resolve().parents[1] / "_plugin_root" / "smartscripts" / "packs"
    assert candidates[0] == expected_repo
    assert candidates[1] == expected_bundled


def test_lazy_imports_do_not_eagerly_load_packs() -> None:
    probe = (
        "import fractalpus.smartscripts.pack_loader as pl\n"
        "def _fail(*args, **kwargs):\n"
        "    raise AssertionError('eager pack load triggered during import')\n"
        "pl.get_packs_dir = _fail\n"
        "pl.load_declarative_packs_in_category = _fail\n"
        "import fractalpus.smartscripts.fleet_ops as fo\n"
        "import fractalpus.commands.humanizer_cmd as hc\n"
        "assert fo._CATALOG is None\n"
        "assert hc.COMMAND_SPEC.name == 'humanizer'\n"
        "print('LAZY_IMPORT_OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", probe],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "LAZY_IMPORT_OK" in proc.stdout
