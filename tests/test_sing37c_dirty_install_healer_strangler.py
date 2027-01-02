"""Behavioral parity & architecture tests for SING-37C (#9938).

Verifies the Strangler-Fig decomposition of ``dirty_install_healer.py`` into
``fractalpus/upgrade_cells/healer_cells/``:
- Facade stays <= 900 LOC with zero top-level circular imports in cells.
- Drift scanning detects stale dists, pip debris, broken wheels, and editable shadows
  while protecting surviving target-version code.
- Atomic repair & rollback safety: optimistic concurrency abort, hooks.json canary
  failure rollback, resilient deletion missing-path no-op & lock retry, tilde sweep.
- Post-heal receipts and zero-touch convergence cycle behavior.
- Facade monkeypatch parity: patching collaborators on ``dirty_install_healer``
  dynamically propagates into the extracted cells at call time.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from fractalpus.upgrade_cells import dirty_install_healer
from fractalpus.upgrade_cells.healer_cells import (
    atomic_repair_cell,
    drift_scanner_cell,
    receipt_verify_cell,
)


def _create_valid_fractalpus_dist(sp_dir: Path, version: str) -> tuple[Path, Path]:
    pkg_dir = sp_dir / "fractalpus"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (pkg_dir / "cli.py").write_text("def main():\n    return 0\n", encoding="utf-8")
    dist_dir = sp_dir / f"fractalpus-{version}.dist-info"
    dist_dir.mkdir(parents=True, exist_ok=True)
    (dist_dir / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: fractalpus\nVersion: {version}\n",
        encoding="utf-8",
    )
    (dist_dir / "RECORD").write_text(
        "fractalpus/__init__.py,sha256=abc,10\n"
        "fractalpus/cli.py,sha256=def,10\n",
        encoding="utf-8",
    )
    return pkg_dir, dist_dir


def test_facade_loc_budget_and_zero_circular_cell_imports() -> None:
    facade_path = Path(dirty_install_healer.__file__)
    loc = len(facade_path.read_text(encoding="utf-8").splitlines())
    assert loc <= 900, f"dirty_install_healer.py exceeded 900 LOC budget: {loc}"

    for mod in (drift_scanner_cell, atomic_repair_cell, receipt_verify_cell):
        cell_path = Path(mod.__file__)
        tree = ast.parse(cell_path.read_text(encoding="utf-8"), filename=str(cell_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert "dirty_install_healer" not in (node.module or ""), cell_path
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert "dirty_install_healer" not in alias.name, cell_path

        probe_code = (
            "import importlib, sys\n"
            f"mod = importlib.import_module({mod.__name__!r})\n"
            "assert 'fractalpus.upgrade_cells.dirty_install_healer' not in sys.modules\n"
        )
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe_code],
            capture_output=True,
            text=True,
            shell=False,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout


def test_drift_scanner_conflicts_debris_and_dirty_states(tmp_path: Path) -> None:
    sp_dir = tmp_path / "site-packages"
    sp_dir.mkdir()
    _create_valid_fractalpus_dist(sp_dir, "2.5.0")

    stale_dist = sp_dir / "fractalpus-2.4.0.dist-info"
    stale_dist.mkdir()
    (stale_dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: fractalpus\nVersion: 2.4.0\n",
        encoding="utf-8",
    )
    debris = sp_dir / "~-ractalpus-2.4.0.dist-info"
    debris.mkdir()

    scan = dirty_install_healer.scan_site_packages_conflicts(
        site_packages_dirs=[sp_dir],
        authoritative_version="2.5.0",
    )
    assert [Path(c["path"]) for c in scan["conflicts"]] == [stale_dist]
    assert [Path(d["path"]) for d in scan["debris"]] == [debris]

    # Editable shadow coexisting with valid wheel dist-info is flagged.
    editable_pth = sp_dir / "__editable__.fractalpus-2.5.0.pth"
    editable_pth.write_text(str(tmp_path) + "\n", encoding="utf-8")
    broken_dist = sp_dir / "fractalpus-2.0.0.dist-info"
    broken_dist.mkdir()

    dirty = dirty_install_healer.detect_dirty_install_states(site_packages_dirs=[sp_dir])
    assert dirty["ok"] is False
    assert any(Path(item["path"]) == editable_pth for item in dirty["editable_shadows"])
    assert any(Path(item["path"]) == broken_dist for item in dirty["broken_wheels"])


def test_atomic_write_hooks_rollback_and_resilient_remove(tmp_path: Path) -> None:
    # Optimistic concurrency abort leaves file untouched.
    target = tmp_path / "state.json"
    target.write_bytes(b'{"v": 1}\n')
    with pytest.raises(RuntimeError, match="concurrent_modification_before_write"):
        dirty_install_healer._write_bytes_atomic(
            target,
            b'{"v": 2}\n',
            expected_bytes=b'{"v": 0}\n',
        )
    assert target.read_bytes() == b'{"v": 1}\n'

    # hooks.json canary failure rolls back to original bytes.
    plugins_dir = tmp_path / "plugins"
    plugin_root = plugins_dir / "fractalpus"
    plugin_root.mkdir(parents=True)
    hooks_path = plugin_root / "hooks.json"
    original_payload = {"hooks": [{"command": "python -m fractalpus hook"}]}
    original_bytes = (json.dumps(original_payload, indent=2) + "\n").encode("utf-8")
    hooks_path.write_bytes(original_bytes)

    res = dirty_install_healer.repair_hooks_json(
        plugins_dir,
        dry_run=False,
        hook_canary_runner=lambda _p: {"ok": False, "error": "simulated_canary_fail"},
    )
    assert res["ok"] is False
    assert res["repaired"] is False
    assert res["restored"] is True
    assert hooks_path.read_bytes() == original_bytes

    # remove_path_resilient treats missing paths as clean no-ops and retries transient locks.
    missing_res = dirty_install_healer.remove_path_resilient(
        tmp_path / "nonexistent",
        remove_fn=lambda p: p.unlink(),
    )
    assert missing_res["ok"] is True
    assert missing_res["already_missing"] is True

    flaky = tmp_path / "flaky.txt"
    flaky.write_text("x", encoding="utf-8")
    calls = {"n": 0}

    def _flaky_remove(path: Path) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            exc = PermissionError("locked")
            exc.winerror = 32  # type: ignore[attr-defined]
            raise exc
        path.unlink()

    retry_res = dirty_install_healer.remove_path_resilient(
        flaky,
        max_retries=3,
        retry_delay_s=0.0,
        remove_fn=_flaky_remove,
    )
    assert retry_res["ok"] is True
    assert retry_res["removed"] is True
    assert retry_res["attempts"] == 2
    assert not flaky.exists()


def test_heal_receipt_and_zero_touch_convergence_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "3.0.0"\n',
        encoding="utf-8",
    )
    plugins_dir = tmp_path / "plugins"
    live_plugin = plugins_dir / "fractalpus"
    live_plugin.mkdir(parents=True)
    (live_plugin / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")
    stale_tilde = live_plugin / "~tmp-stale"
    stale_tilde.mkdir()
    shadow_plugin = plugins_dir / "fractalpus.staging"
    shadow_plugin.mkdir()
    sp_dir = tmp_path / "site-packages"
    sp_dir.mkdir()
    _create_valid_fractalpus_dist(sp_dir, "3.0.0")
    receipt_path = tmp_path / "receipts" / "heal.json"

    monkeypatch.setattr(
        dirty_install_healer,
        "probe_all_local_pythons",
        lambda **_kw: {"/py": {"ok": True, "version": "3.0.0"}},
    )
    monkeypatch.setattr(
        dirty_install_healer,
        "heal_hollow_namespaces",
        lambda **_kw: {
            "ok": True,
            "healed": False,
            "dry_run": False,
            "probed": [],
            "hollow_detected": [],
            "quarantined": [],
            "skipped_real": [],
            "errors": [],
        },
    )
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("FRACTALPUS_UPGRADE_LOCK", str(tmp_path / "u.lock"))

    heal_res = dirty_install_healer.heal_dirty_install(
        repo_root=repo,
        plugins_dir=plugins_dir,
        home_dir=tmp_path,
        site_packages_dirs=[sp_dir],
        receipt_path=receipt_path,
        process_lister=list,
        run_doctor_check=False,
        retry_delay_s=0.0,
    )
    assert heal_res["ok"] is True, heal_res["errors"]
    assert receipt_path.is_file()
    saved = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert saved["event"] == "dirty_install_heal"
    assert saved["ok"] is True

    # Sweep stale tilde dir via zero-touch convergence cycle.
    conv = dirty_install_healer.run_zero_touch_convergence_cycle(
        repo,
        plugins_dir,
        retry_delay_s=0.0,
    )
    assert conv["ok"] is True
    assert conv["converged"] is True
    assert not stale_tilde.exists()
    assert not shadow_plugin.exists()


def test_facade_monkeypatch_parity_propagates_to_cells(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    recorded_cmds: list[list[str]] = []

    class _Proc:
        returncode = 0

    def _fake_run(cmd: list[str], **_kwargs: Any) -> _Proc:
        recorded_cmds.append(list(cmd))
        return _Proc()

    with monkeypatch.context() as mp:
        mp.setattr(dirty_install_healer.os, "name", "nt")
        mp.setattr(dirty_install_healer.subprocess, "run", _fake_run)
        assert dirty_install_healer._default_kill_pid(424242) is True
    assert recorded_cmds == [["taskkill", "/PID", "424242", "/F"]]

    repo = tmp_path / "repo"
    repo.mkdir()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    discovered_sp = tmp_path / "custom-sp"
    discovered_sp.mkdir()
    monkeypatch.setattr(
        dirty_install_healer,
        "probe_all_local_pythons",
        lambda **_kw: {"/custom-py": {"ok": True, "version": "9.9.9"}},
    )
    monkeypatch.setattr(
        dirty_install_healer,
        "heal_hollow_namespaces",
        lambda **_kw: {
            "ok": True,
            "healed": False,
            "dry_run": True,
            "probed": [],
            "hollow_detected": [],
            "quarantined": [],
            "skipped_real": [],
            "errors": [],
        },
    )
    heal = dirty_install_healer.heal_dirty_install(
        repo_root=repo,
        plugins_dir=plugins_dir,
        home_dir=tmp_path,
        site_packages_dirs=[discovered_sp],
        dry_run=True,
        process_lister=list,
        run_doctor_check=False,
    )
    assert heal["split_brain"]["interpreter_versions"] == {"/custom-py": "9.9.9"}
    assert heal["split_brain"]["site_packages_dirs"] == [str(discovered_sp)]
