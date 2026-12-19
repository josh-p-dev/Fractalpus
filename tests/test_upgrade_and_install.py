"""Tests for single-source SemVer, `fractalpus status`, and Windows NTFS junction install."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus_cli  # noqa: E402


def _run_cli(
    *args: str,
    env_extra: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["FRACTALPUS_ROOT"] = str(REPO_ROOT)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "fractalpus_cli.py"), *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _read_pyproject_version(repo_root: Path) -> str:
    raw = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    try:
        import tomllib  # type: ignore[import-not-found]

        return str(tomllib.loads(raw)["project"]["version"])
    except ModuleNotFoundError:
        match = re.search(r'^version\s*=\s*["\']([^"\']+)["\']\s*$', raw, re.MULTILINE)
        assert match is not None, "version not found in pyproject.toml"
        return match.group(1)


def _make_fake_plugin(root: Path, version: str = "2.3.4", name: str = "fractalpus") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": name, "displayName": "Fake Plugin", "version": version}, indent=2),
        encoding="utf-8",
    )
    (root / "marker.txt").write_text("do-not-delete-source\n", encoding="utf-8")
    return root


def test_semver_single_source_parity() -> None:
    plugin_ver = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))["version"]
    pyproject_ver = _read_pyproject_version(REPO_ROOT)
    helper_ver = fractalpus_cli.get_plugin_version(REPO_ROOT)

    assert plugin_ver == "1.0.0"
    assert pyproject_ver == plugin_ver
    assert helper_ver == plugin_ver

    for flag in ("--version", "-V"):
        proc = _run_cli(flag)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == f"fractalpus {plugin_ver}"


def test_get_plugin_version_fallback_to_pyproject(tmp_path: Path) -> None:
    fake = tmp_path / "pkg"
    fake.mkdir()
    (fake / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "9.8.7"\n',
        encoding="utf-8",
    )
    assert fractalpus_cli.get_plugin_version(fake) == "9.8.7"

    # plugin.json takes precedence over pyproject.toml
    (fake / "plugin.json").write_text(json.dumps({"version": "9.9.0"}), encoding="utf-8")
    assert fractalpus_cli.get_plugin_version(fake) == "9.9.0"

    # Empty dir falls back safely
    empty = tmp_path / "empty"
    empty.mkdir()
    assert fractalpus_cli.get_plugin_version(empty) == "0.0.0"


def test_install_copy_and_force_replace(tmp_path: Path) -> None:
    target = tmp_path / "plugins" / "fractalpus"
    proc = _run_cli("install", "--mode", "copy", "--target", str(target))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "copied" in proc.stdout
    assert (target / "plugin.json").is_file()
    assert not (target / ".git").exists()
    assert fractalpus_cli._detect_install_mode(target) == "copy"

    # Without --force, refuse overwrite
    fail_proc = _run_cli("install", "--mode", "copy", "--target", str(target))
    assert fail_proc.returncode == 1
    assert "--force" in fail_proc.stderr

    # With --force, replace cleanly
    sentinel = target / "stale_file.txt"
    sentinel.write_text("stale\n", encoding="utf-8")
    ok_proc = _run_cli("install", "--mode", "copy", "--target", str(target), "--force")
    assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr
    assert not sentinel.exists()
    assert (target / "plugin.json").is_file()


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junction test")
def test_install_mode_junction_and_force_preserves_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _make_fake_plugin(tmp_path / "src with spaces", version="1.2.3")
    dst = tmp_path / "plugins with spaces" / "fractalpus"
    monkeypatch.setenv("FRACTALPUS_ROOT", str(src))

    rc = fractalpus_cli.main(["install", "--mode", "junction", "--target", str(dst)])
    assert rc == 0
    assert fractalpus_cli._is_junction(dst) is True
    assert fractalpus_cli._detect_install_mode(dst) == "junction"
    assert (dst / "marker.txt").read_text(encoding="utf-8") == "do-not-delete-source\n"

    # Force-replace junction with a static copy MUST NOT delete source files!
    rc2 = fractalpus_cli.main(["install", "--mode", "copy", "--target", str(dst), "--force"])
    assert rc2 == 0
    assert fractalpus_cli._is_junction(dst) is False
    assert fractalpus_cli._detect_install_mode(dst) == "copy"
    assert (src / "marker.txt").is_file(), "source file was deleted when replacing junction!"
    assert (src / "marker.txt").read_text(encoding="utf-8") == "do-not-delete-source\n"


@pytest.mark.skipif(os.name != "nt", reason="Windows NTFS junction fallback test")
def test_install_mode_link_falls_back_to_junction_before_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    src = _make_fake_plugin(tmp_path / "upstream_src", version="1.0.0")
    dst = tmp_path / "plugins" / "fractalpus"
    monkeypatch.setenv("FRACTALPUS_ROOT", str(src))

    def _deny_symlink(*_args: object, **_kwargs: object) -> None:
        raise OSError(1314, "A required privilege is not held by the client")

    monkeypatch.setattr(os, "symlink", _deny_symlink)

    # Test both default --mode link and backwards-compatible --mode symlink
    for mode in ("link", "symlink"):
        rc = fractalpus_cli.main(["install", "--mode", mode, "--target", str(dst), "--force"])
        out = capsys.readouterr().out
        assert rc == 0
        assert f"junctioned {dst} -> {src}" in out
        assert fractalpus_cli._is_junction(dst) is True
        assert (src / "marker.txt").is_file()


def test_is_junction_py310_reparse_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_dir = tmp_path / "rep_dir"
    fake_dir.mkdir()

    monkeypatch.delattr(os.path, "isjunction", raising=False)
    monkeypatch.setattr(os, "name", "nt")

    def _fake_lstat_mount(_path: Path) -> object:
        return types.SimpleNamespace(
            st_file_attributes=0x0400,
            st_reparse_tag=0xA0000003,
            st_mode=0,
        )

    def _fake_lstat_symlink(_path: Path) -> object:
        return types.SimpleNamespace(
            st_file_attributes=0x0400,
            st_reparse_tag=0xA000000C,
            st_mode=0,
        )

    def _fake_lstat_plain(_path: Path) -> object:
        return types.SimpleNamespace(
            st_file_attributes=0x0010,
            st_reparse_tag=0,
            st_mode=0,
        )

    monkeypatch.setattr(os, "lstat", _fake_lstat_mount)
    assert fractalpus_cli._is_junction(fake_dir) is True

    monkeypatch.setattr(os, "lstat", _fake_lstat_symlink)
    assert fractalpus_cli._is_junction(fake_dir) is False

    monkeypatch.setattr(os, "lstat", _fake_lstat_plain)
    assert fractalpus_cli._is_junction(fake_dir) is False


def test_install_rejects_self_target() -> None:
    proc = _run_cli("install", "--mode", "copy", "--target", str(REPO_ROOT), "--force")
    assert proc.returncode == 1
    assert "cannot be the plugin source root itself" in proc.stderr


def test_status_not_installed_and_repo_metadata(tmp_path: Path) -> None:
    repo = tmp_path / "sample_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    (ops / "fractalpus.json").write_text(json.dumps({"schema_version": "1.2"}), encoding="utf-8")
    (ops / "ORG_CONFIG.json").write_text(json.dumps({"schema_version": "0.9"}), encoding="utf-8")
    (ops / "fractalpus.local.json").write_text(json.dumps({"models": {}}), encoding="utf-8")
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    proc = _run_cli("status", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)

    assert Path(data["plugin_root"]).resolve() == REPO_ROOT.resolve()
    assert data["upstream_version"] == "1.0.0"
    assert Path(data["installed_path"]) == plugins_dir.resolve() / "fractalpus"
    assert data["install_mode"] == "not_installed"
    assert data["install_target"] is None
    assert data["installed_version"] is None
    assert data["up_to_date"] is False
    assert data["legacy_plugins"] == []
    assert data["repo"]["repo_schema_version"] == "1.2"
    assert data["repo"]["has_legacy_org_config"] is True
    assert data["repo"]["has_local_override"] is True
    assert Path(data["repo"]["repo_config_path"]) == (ops / "fractalpus.json").resolve()

    # Human-readable mode also succeeds cleanly
    human = _run_cli("status", "--repo", str(repo), "--plugins-dir", str(plugins_dir))
    assert human.returncode == 0
    assert "install_mode      : not_installed" in human.stdout
    assert "schema_version    : 1.2" in human.stdout


def test_status_copy_install_and_legacy_plugin_detection(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugins_dir = tmp_path / "plugins"
    dst = plugins_dir / "fractalpus"

    assert _run_cli("install", "--mode", "copy", "--target", str(dst)).returncode == 0

    # Add conflicting legacy sibling plugins
    legacy_dir = plugins_dir / "megaultraswarm"
    legacy_dir.mkdir()
    (legacy_dir / "plugin.json").write_text(
        json.dumps({"name": "megaultraswarm", "displayName": "MegaUltraSwarm", "version": "0.9.0"}),
        encoding="utf-8",
    )
    dup_dir = plugins_dir / "fractalpus-alt"
    dup_dir.mkdir()
    (dup_dir / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "displayName": "Duplicate Copy", "version": "0.8.0"}),
        encoding="utf-8",
    )
    unrelated_dir = plugins_dir / "cloudflare"
    unrelated_dir.mkdir()
    (unrelated_dir / "plugin.json").write_text(
        json.dumps({"name": "cloudflare", "displayName": "Cloudflare", "version": "1.0.0"}),
        encoding="utf-8",
    )

    proc = _run_cli("status", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)

    assert data["install_mode"] == "copy"
    assert data["install_target"] is None
    assert data["installed_version"] == "1.0.0"
    assert data["up_to_date"] is True
    assert data["repo"]["has_legacy_org_config"] is False
    assert data["repo"]["has_local_override"] is False

    legacy_names = {item["name"] for item in data["legacy_plugins"]}
    assert legacy_names == {"megaultraswarm", "fractalpus-alt"}

    # Simulate stale copy version
    meta_path = dst / "plugin.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["version"] = "0.5.0"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    stale = json.loads(
        _run_cli("status", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json").stdout
    )
    assert stale["installed_version"] == "0.5.0"
    assert stale["up_to_date"] is False


def test_status_linked_install_mode(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugins_dir = tmp_path / "plugins"
    dst = plugins_dir / "fractalpus"

    mode = "junction" if os.name == "nt" else "symlink"
    proc_inst = _run_cli("install", "--mode", mode, "--target", str(dst))
    assert proc_inst.returncode == 0, proc_inst.stdout + proc_inst.stderr

    proc = _run_cli("status", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)

    assert data["install_mode"] == mode
    assert data["install_target"] is not None
    assert Path(data["install_target"]).resolve() == REPO_ROOT.resolve()
    assert data["installed_version"] == "1.0.0"
    assert data["up_to_date"] is True
