"""Adversarial test suite for dirty-install heal & stale-metadata eviction parity verifier."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from fractalpus.upgrade_cells import dirty_install_healer
from fractalpus.upgrade_cells.dirty_install_heal_parity_verifier import (
    _FORBIDDEN_ETA_KEYS,
    build_heal_receipt,
    capture_site_packages_snapshot,
    compute_heal_receipt_sha384,
    verify_dirty_install_heal_parity,
    verify_heal_receipt,
    write_heal_receipt_atomic,
)


def _create_dist_info(sp_dir: Path, name: str, version: str, *, include_record: bool = True) -> Path:
    dist_dir = sp_dir / f"{name}-{version}.dist-info"
    dist_dir.mkdir(parents=True, exist_ok=True)
    (dist_dir / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        encoding="utf-8",
    )
    if include_record and name.lower() == "fractalpus":
        (dist_dir / "RECORD").write_text(
            "fractalpus/__init__.py,sha256=abc,10\n"
            "fractalpus/cli.py,sha256=def,10\n",
            encoding="utf-8",
        )
    return dist_dir


def _create_active_package(sp_dir: Path, version: str) -> Path:
    pkg_dir = sp_dir / "fractalpus"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (pkg_dir / "cli.py").write_text("def main():\n    return 0\n", encoding="utf-8")
    return pkg_dir


def _create_third_party(sp_dir: Path, name: str = "examplelib", version: str = "1.2.3") -> tuple[Path, Path]:
    dist = _create_dist_info(sp_dir, name, version, include_record=False)
    mod = sp_dir / f"{name}.py"
    mod.write_text(f'VALUE = "{version}"\n', encoding="utf-8")
    return dist, mod


def _assert_no_eta_keys(obj: object) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert str(k).strip().lower() not in _FORBIDDEN_ETA_KEYS, f"Unexpected ETA key: {k}"
            _assert_no_eta_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_eta_keys(item)


def test_clean_heal_convergence_and_preservation(tmp_path: Path) -> None:
    sp_dir = tmp_path / "site-packages"
    plugins_dir = tmp_path / "plugins"
    sp_dir.mkdir()
    plugins_dir.mkdir()

    auth_ver = "2.5.0"
    _create_active_package(sp_dir, auth_ver)
    active_dist = _create_dist_info(sp_dir, "fractalpus", auth_ver)
    tp_dist, tp_mod = _create_third_party(sp_dir, "examplelib", "1.2.3")

    stale_dist = _create_dist_info(sp_dir, "fractalpus", "2.4.0")
    stale_egg = sp_dir / "fractalpus-2.3.0-py3.11.egg-info"
    stale_egg.mkdir()
    debris = sp_dir / "~-ractalpus-2.4.0.dist-info"
    debris.mkdir()
    shadow_plugin = plugins_dir / "fractalpus.shadow.old"
    shadow_plugin.mkdir()

    before = capture_site_packages_snapshot(
        [sp_dir],
        authoritative_version=auth_ver,
        plugins_dir=plugins_dir,
    )

    # Simulate heal evicting stale metadata, debris, and shadow plugin dir.
    shutil.rmtree(stale_dist)
    shutil.rmtree(stale_egg)
    shutil.rmtree(debris)
    shutil.rmtree(shadow_plugin)

    result = verify_dirty_install_heal_parity(
        site_packages_dirs=[sp_dir],
        before_snapshot=before,
        authoritative_version=auth_ver,
        plugins_dir=plugins_dir,
        timestamp_utc="2027-01-01T00:00:00Z",
    )

    assert result["ok"] is True
    assert result["converged"] is True
    assert result["violations"] == []
    assert str(stale_dist).replace("\\", "/") in result["evicted_paths"]
    assert str(stale_egg).replace("\\", "/") in result["evicted_paths"]
    assert str(debris).replace("\\", "/") in result["evicted_paths"]
    assert str(shadow_plugin).replace("\\", "/") in result["evicted_paths"]
    assert str(active_dist).replace("\\", "/") in result["preserved_active_paths"]
    assert str(tp_dist).replace("\\", "/") in result["preserved_third_party_paths"]
    assert str(tp_mod).replace("\\", "/") in result["preserved_third_party_paths"]
    assert verify_heal_receipt(result["receipt"])["ok"] is True
    _assert_no_eta_keys(result)


def test_residual_stale_dist_info_and_version_drift_fail_closed(tmp_path: Path) -> None:
    sp_dir = tmp_path / "site-packages"
    sp_dir.mkdir()
    auth_ver = "2.5.0"
    _create_active_package(sp_dir, auth_ver)
    _create_dist_info(sp_dir, "fractalpus", auth_ver)
    _create_dist_info(sp_dir, "fractalpus", "2.4.0")

    before = capture_site_packages_snapshot([sp_dir], authoritative_version=auth_ver)
    result = verify_dirty_install_heal_parity(
        site_packages_dirs=[sp_dir],
        before_snapshot=before,
        authoritative_version=auth_ver,
        timestamp_utc="2027-01-01T00:00:00Z",
    )

    codes = {v["code"] for v in result["violations"]}
    assert result["ok"] is False
    assert result["converged"] is False
    assert "RESIDUAL_STALE_DIST_INFO" in codes
    assert "VERSION_DRIFT" in codes


def test_residual_egg_info_debris_and_shadow_plugin_fail_closed(tmp_path: Path) -> None:
    sp_dir = tmp_path / "site-packages"
    plugins_dir = tmp_path / "plugins"
    sp_dir.mkdir()
    plugins_dir.mkdir()

    auth_ver = "2.5.0"
    _create_active_package(sp_dir, auth_ver)
    _create_dist_info(sp_dir, "fractalpus", auth_ver)
    (sp_dir / "fractalpus-2.3.0.egg-info").mkdir()
    (sp_dir / "~-ractalpus-2.3.0.dist-info").mkdir()
    (plugins_dir / "fractalpus.bak").mkdir()

    before = capture_site_packages_snapshot(
        [sp_dir],
        authoritative_version=auth_ver,
        plugins_dir=plugins_dir,
    )
    result = verify_dirty_install_heal_parity(
        site_packages_dirs=[sp_dir],
        before_snapshot=before,
        authoritative_version=auth_ver,
        plugins_dir=plugins_dir,
        timestamp_utc="2027-01-01T00:00:00Z",
    )

    codes = {v["code"] for v in result["violations"]}
    assert result["ok"] is False
    assert "RESIDUAL_STALE_EGG_INFO" in codes
    assert "RESIDUAL_PIP_DEBRIS" in codes
    assert "RESIDUAL_SHADOW_PLUGIN_DIR" in codes


def test_missing_active_metadata_and_code_fail_closed(tmp_path: Path) -> None:
    sp_dir = tmp_path / "site-packages"
    sp_dir.mkdir()
    auth_ver = "2.5.0"

    before = capture_site_packages_snapshot([sp_dir], authoritative_version=auth_ver)
    result = verify_dirty_install_heal_parity(
        site_packages_dirs=[sp_dir],
        before_snapshot=before,
        authoritative_version=auth_ver,
        timestamp_utc="2027-01-01T00:00:00Z",
    )

    codes = {v["code"] for v in result["violations"]}
    assert result["ok"] is False
    assert "MISSING_ACTIVE_METADATA" in codes
    assert "MISSING_ACTIVE_CODE" in codes


def test_third_party_deleted_or_corrupted_fails_closed(tmp_path: Path) -> None:
    sp_dir = tmp_path / "site-packages"
    sp_dir.mkdir()
    auth_ver = "2.5.0"
    _create_active_package(sp_dir, auth_ver)
    _create_dist_info(sp_dir, "fractalpus", auth_ver)
    tp_dist, tp_mod = _create_third_party(sp_dir, "examplelib", "1.2.3")

    before = capture_site_packages_snapshot([sp_dir], authoritative_version=auth_ver)

    shutil.rmtree(tp_dist)
    tp_mod.write_text('VALUE = "TAMPERED"\n', encoding="utf-8")

    result = verify_dirty_install_heal_parity(
        site_packages_dirs=[sp_dir],
        before_snapshot=before,
        authoritative_version=auth_ver,
        timestamp_utc="2027-01-01T00:00:00Z",
    )

    codes = {v["code"] for v in result["violations"]}
    assert result["ok"] is False
    assert "MISSING_THIRD_PARTY_PACKAGE" in codes
    assert "CORRUPTED_THIRD_PARTY_PACKAGE" in codes


def test_receipt_determinism_tamper_detection_and_atomic_write(tmp_path: Path) -> None:
    kwargs = {
        "authoritative_version": "2.5.0",
        "ok": True,
        "converged": True,
        "evicted_paths": ["b", "a"],
        "preserved_active_paths": ["p2", "p1"],
        "preserved_third_party_paths": ["t1"],
        "violations": [],
        "timestamp_utc": "2027-01-01T00:00:00Z",
    }
    r1 = build_heal_receipt(**kwargs)
    r2 = build_heal_receipt(**kwargs)
    assert r1 == r2
    assert r1["payload_sha384"] == r2["payload_sha384"]
    assert len(r1["payload_sha384"]) == 96
    assert verify_heal_receipt(r1)["ok"] is True

    # Non-dict rejected
    assert verify_heal_receipt("not-a-dict")["ok"] is False

    # Mutated field rejected
    tampered = dict(r1)
    tampered["ok"] = False
    assert verify_heal_receipt(tampered)["ok"] is False

    # Truncated digest rejected
    truncated = dict(r1)
    truncated["payload_sha384"] = r1["payload_sha384"][:16]
    assert verify_heal_receipt(truncated)["ok"] is False

    # Missing field rejected
    missing = dict(r1)
    missing.pop("evicted_paths")
    assert verify_heal_receipt(missing)["ok"] is False

    # Forbidden #8277 ETA field rejected even with valid recomputed hash
    with_eta = dict(r1)
    with_eta["eta_seconds"] = 12
    with_eta["payload_sha384"] = compute_heal_receipt_sha384(with_eta)
    eta_check = verify_heal_receipt(with_eta)
    assert eta_check["ok"] is False
    assert any("ETA" in e for e in eta_check["errors"])

    # Atomic write round-trip
    out_path = tmp_path / "receipts" / "heal_parity.json"
    written = write_heal_receipt_atomic(out_path, r1)
    assert written == out_path
    loaded = json.loads(out_path.read_text(encoding="utf-8"))
    assert verify_heal_receipt(loaded)["ok"] is True
    _assert_no_eta_keys(loaded)

    with pytest.raises(ValueError, match="invalid heal receipt"):
        write_heal_receipt_atomic(out_path, tampered)


def test_dirty_install_healer_delegator_runs_live_parity_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tempfile

    repo_root = tmp_path / "repo"
    sp_dir = tmp_path / "site-packages"
    plugins_dir = tmp_path / "plugins"
    lock_tmp = tmp_path / "tmp"
    receipt_path = tmp_path / "receipts" / "delegated_parity.json"
    repo_root.mkdir()
    sp_dir.mkdir()
    plugins_dir.mkdir()
    lock_tmp.mkdir()

    auth_ver = "2.5.0"
    (repo_root / "pyproject.toml").write_text(
        f'[project]\nname = "fractalpus"\nversion = "{auth_ver}"\n',
        encoding="utf-8",
    )
    _create_active_package(sp_dir, auth_ver)
    active_dist = _create_dist_info(sp_dir, "fractalpus", auth_ver)
    tp_dist, tp_mod = _create_third_party(sp_dir, "examplelib", "1.2.3")
    stale_egg = sp_dir / "fractalpus-2.3.0-py3.11.egg-info"
    stale_egg.mkdir()
    debris = sp_dir / "~-ractalpus-2.4.0.dist-info"
    debris.mkdir()

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("TEMP", str(lock_tmp))
    monkeypatch.setenv("TMP", str(lock_tmp))
    monkeypatch.setenv("TMPDIR", str(lock_tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(lock_tmp))
    monkeypatch.setattr(
        dirty_install_healer,
        "_default_list_mcp_processes",
        list,
    )
    monkeypatch.setattr(
        dirty_install_healer,
        "scan_path_shadow_binaries",
        lambda **_kw: {"ok": True, "shadows": [], "binaries": []},
    )

    result = dirty_install_healer.verify_dirty_install_heal_parity(
        repo_root=repo_root,
        site_packages_dirs=[sp_dir],
        plugins_dir=plugins_dir,
        authoritative_version=auth_ver,
        run_doctor_check=False,
        receipt_path=receipt_path,
        timestamp_utc="2027-01-01T00:00:00Z",
    )

    assert "pre_scan" in result
    assert "heal_result" in result
    assert isinstance(result["receipt"], dict)
    assert verify_heal_receipt(result["receipt"])["ok"] is True
    assert str(active_dist).replace("\\", "/") in result["preserved_active_paths"]
    assert str(tp_dist).replace("\\", "/") in result["preserved_third_party_paths"]
    assert str(tp_mod).replace("\\", "/") in result["preserved_third_party_paths"]
    assert receipt_path.is_file()
    assert not stale_egg.exists()
    assert not debris.exists()
    assert result["ok"] is True
    assert result["converged"] is True
    _assert_no_eta_keys(result)
