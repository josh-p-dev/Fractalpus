"""Tests for multi-Python version parity check and `--owned-glob` cold-start regression (#6723)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fractalpus.bus.launch_cells.worktree_and_gh import _write_cold_start_shift_card
from fractalpus.doctor_cells.env_parity import (
    CELL_CHECKS,
    _check_parity_multipython_version,
)


def _write_fake_dist_info(venv_dir: Path, version: str, *, layout: str = "win") -> None:
    if layout == "win":
        sp = venv_dir / "Lib" / "site-packages"
    else:
        sp = venv_dir / "lib" / "python3.12" / "site-packages"
    dist_info = sp / f"fractalpus-{version}.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: fractalpus\nVersion: {version}\n",
        encoding="utf-8",
    )


def _write_fake_plugin_manifest(plugins_dir: Path, version: str, rel: str = "plugin.json") -> None:
    p = plugins_dir / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"name": "fractalpus", "version": version}), encoding="utf-8")


def test_multipython_parity_registered_in_cell_checks() -> None:
    assert "parity.multipython_version" in CELL_CHECKS
    assert CELL_CHECKS["parity.multipython_version"] is _check_parity_multipython_version


def test_multipython_parity_detects_mismatch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    venv = repo / ".venv"
    _write_fake_dist_info(venv, "1.2.3", layout="win")

    shim_venv = tmp_path / "shim_venv"
    _write_fake_dist_info(shim_venv, "1.2.4", layout="win")
    fake_shim = shim_venv / "Scripts" / "fractalpus.exe"
    fake_shim.parent.mkdir(parents=True, exist_ok=True)
    fake_shim.write_text("", encoding="utf-8")

    plugins_dir = tmp_path / "plugin"
    _write_fake_plugin_manifest(plugins_dir, "1.2.5")

    with patch("fractalpus.doctor_cells.env_parity.shutil.which", return_value=str(fake_shim)):
        result = _check_parity_multipython_version(repo, {"plugins_dir": plugins_dir})

    assert result["status"] == "warn"
    assert result["remediation"] == "fractalpus upgrade"
    assert result["evidence"]["unique_versions"] == ["1.2.3", "1.2.4", "1.2.5"]
    assert len(result["evidence"]["versions"]) == 3


def test_multipython_parity_ok_when_aligned(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    venv = repo / ".venv"
    _write_fake_dist_info(venv, "2.0.0", layout="posix")

    shim_venv = tmp_path / "shim_venv"
    _write_fake_dist_info(shim_venv, "2.0.0", layout="posix")
    fake_shim = shim_venv / "bin" / "fractalpus"
    fake_shim.parent.mkdir(parents=True, exist_ok=True)
    fake_shim.write_text("", encoding="utf-8")

    plugins_dir = tmp_path / "plugin"
    _write_fake_plugin_manifest(plugins_dir, "2.0.0", rel=".codex-plugin/plugin.json")

    with patch("fractalpus.doctor_cells.env_parity.shutil.which", return_value=str(fake_shim)):
        result = _check_parity_multipython_version(repo, {"plugins_dir": plugins_dir})

    assert result["status"] == "ok"
    assert result["evidence"]["unique_versions"] == ["2.0.0"]


def test_multipython_parity_ok_when_single_or_none(tmp_path: Path) -> None:
    repo = tmp_path / "empty_repo"
    repo.mkdir(parents=True, exist_ok=True)

    with patch("fractalpus.doctor_cells.env_parity.shutil.which", return_value=None):
        result = _check_parity_multipython_version(repo, {})

    assert result["status"] == "ok"
    assert result["evidence"]["versions"] == {}


def test_write_cold_start_shift_card_persists_owned_globs(tmp_path: Path) -> None:
    class _FakeOb:
        pcp_engine = None
        _atomic_write_json = None

    shifts_dir = tmp_path / "shifts"
    written = _write_cold_start_shift_card(
        _FakeOb(),
        conversation_id="cid-owned-glob-test",
        level="L3",
        role="builder",
        slot="ty2",
        title="TY-2 regression",
        workspace_root=tmp_path,
        shifts_dir=str(shifts_dir),
        no_central_index=True,
        owned_globs=["fractalpus/doctor_cells/env_parity.py", "tests/test_*.py"],
        owned_glob="fractalpus/doctor_cells/env_parity.py",
    )

    assert len(written) == 1
    card = json.loads(written[0].read_text(encoding="utf-8"))
    assert card["conversation_id"] == "cid-owned-glob-test"
    assert card["owned_globs"] == ["fractalpus/doctor_cells/env_parity.py", "tests/test_*.py"]
    assert card["owned_glob"] == "fractalpus/doctor_cells/env_parity.py"
