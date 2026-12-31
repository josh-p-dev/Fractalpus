"""Downstream fidelity tests for fractalpus.feedback.collector (#6722)."""

from __future__ import annotations

from pathlib import Path

from fractalpus.feedback import collector


def _make_downstream_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "downstream-app"
    (repo / ".ops").mkdir(parents=True)
    (repo / ".ops" / "fractalpus.json").write_text("{}", encoding="utf-8")
    return repo


def test_downstream_skills_count_uses_plugin_root(tmp_path: Path, monkeypatch) -> None:
    repo = _make_downstream_repo(tmp_path)
    plugin_root = tmp_path / "plugin_root"
    for name in ("alpha", "beta", ".hidden"):
        (plugin_root / "skills" / name).mkdir(parents=True)

    monkeypatch.setattr(collector, "_get_plugin_root", lambda: plugin_root)
    monkeypatch.setattr(collector.fractalpus, "__file__", str(tmp_path / "site" / "fractalpus" / "__init__.py"))

    meta = collector.collect_runtime_metadata(repo)
    assert meta["install_channel"] == "project-installed"
    assert meta["skills_count"] == 2


def test_source_editable_checkout_does_not_double_count_skills(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "fractalpus-src"
    (repo / ".git").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nversion = "0.0.1"\n', encoding="utf-8")
    for name in ("one", "two", "three"):
        (repo / "skills" / name).mkdir(parents=True)

    monkeypatch.setattr(collector, "_get_plugin_root", lambda: repo)
    monkeypatch.setattr(collector.fractalpus, "__file__", str(repo / "fractalpus" / "__init__.py"))

    meta = collector.collect_runtime_metadata(repo)
    assert meta["install_channel"] == "source-editable"
    assert meta["skills_count"] == 3


def test_native_binary_status_detects_package_plugin_and_path(tmp_path: Path, monkeypatch) -> None:
    repo = _make_downstream_repo(tmp_path)
    empty_plugin = tmp_path / "empty_plugin"
    empty_plugin.mkdir()
    monkeypatch.setattr(collector, "_get_plugin_root", lambda: empty_plugin)
    monkeypatch.setattr(collector.fractalpus, "__file__", str(tmp_path / "site" / "fractalpus" / "__init__.py"))
    monkeypatch.setattr(collector.shutil, "which", lambda _name: None)

    assert collector.collect_runtime_metadata(repo)["native_binary_status"] == "python-fallback"

    # 1. Package _native directory
    pkg_native = tmp_path / "site" / "fractalpus" / "_native"
    pkg_native.mkdir(parents=True)
    (pkg_native / "fractalpus_native.pyd").write_bytes(b"bin")
    assert collector.collect_runtime_metadata(repo)["native_binary_status"] == "available"

    # 2. Plugin root native/target/release
    (pkg_native / "fractalpus_native.pyd").unlink()
    assert collector.collect_runtime_metadata(repo)["native_binary_status"] == "python-fallback"
    rel_dir = empty_plugin / "native" / "target" / "release"
    rel_dir.mkdir(parents=True)
    (rel_dir / "fractalpus-native.exe").write_bytes(b"bin")
    assert collector.collect_runtime_metadata(repo)["native_binary_status"] == "available"

    # 3. PATH lookup via shutil.which
    (rel_dir / "fractalpus-native.exe").unlink()
    assert collector.collect_runtime_metadata(repo)["native_binary_status"] == "python-fallback"
    monkeypatch.setattr(collector.shutil, "which", lambda name: "/usr/bin/fractalpus-native" if name == "fractalpus-native" else None)
    assert collector.collect_runtime_metadata(repo)["native_binary_status"] == "available"


def test_smartscripts_count_excludes_recursive_run_receipts(tmp_path: Path) -> None:
    repo = _make_downstream_repo(tmp_path)
    # Noisy run receipts under .ops/smartscripts/
    receipts_dir = repo / ".ops" / "smartscripts" / "runs" / "2026-12-31"
    receipts_dir.mkdir(parents=True)
    for i in range(5):
        (receipts_dir / f"run_{i}.json").write_text("{}", encoding="utf-8")

    # Real registered packs
    ops_packs = repo / ".ops" / "smartscripts" / "packs"
    ops_packs.mkdir(parents=True)
    (ops_packs / "custom_pack.json").write_text("{}", encoding="utf-8")
    (ops_packs / "my_pack_dir").mkdir()

    ss_packs = repo / "smartscripts" / "packs"
    ss_packs.mkdir(parents=True)
    (ss_packs / "core_pack.json").write_text("{}", encoding="utf-8")
    (repo / "smartscripts" / "top_level.py").write_text("# script\n", encoding="utf-8")

    meta = collector.collect_runtime_metadata(repo)
    ops = collector.collect_ops_signals(repo)
    assert meta["smartscripts_count"] == 4
    assert ops["smartscripts_count"] == 4


def test_shift_handoffs_count_excludes_shifts_count(tmp_path: Path) -> None:
    repo = _make_downstream_repo(tmp_path)
    shifts_dir = repo / ".ops" / "shifts" / "shift-001"
    shifts_dir.mkdir(parents=True)
    for i in range(4):
        (shifts_dir / f"event_{i}.json").write_text("{}", encoding="utf-8")

    handoffs_dir = repo / ".ops" / "handoffs"
    handoffs_dir.mkdir(parents=True)
    (handoffs_dir / "h1.md").write_text("# handoff\n", encoding="utf-8")
    (repo / ".ops" / "SHIFT_HANDOFF.json").write_text("{}", encoding="utf-8")

    ops = collector.collect_ops_signals(repo)
    assert ops["shifts_count"] == 4
    assert ops["shift_handoffs_count"] == 2
