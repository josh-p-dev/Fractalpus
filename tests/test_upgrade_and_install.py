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

    assert re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", plugin_ver)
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
    assert data["upstream_version"] == fractalpus_cli.get_plugin_version(REPO_ROOT)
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
    assert data["installed_version"] == fractalpus_cli.get_plugin_version(REPO_ROOT)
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
    assert data["installed_version"] == fractalpus_cli.get_plugin_version(REPO_ROOT)
    assert data["up_to_date"] is True


# ---------------------------------------------------------------------------
# Issue #6: migrations.py & `fractalpus upgrade` lifecycle tests
# ---------------------------------------------------------------------------


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink() or fractalpus_cli._is_junction(p):
            snap[rel] = f"LINK:{os.readlink(p)}".encode("utf-8")
        elif p.is_file():
            snap[rel] = p.read_bytes()
    return snap


def test_upgrade_migrates_legacy_org_config_and_preserves_falsy_overrides(tmp_path: Path) -> None:
    repo = tmp_path / "legacy_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    legacy_cfg = {
        "schema_version": "0.9",
        "org_name": "LegacyOrg",
        "default_l0_model": "custom-l0",
        "default_l1_model": "custom-l1",
        "default_l2_model": "custom-l2",
        "default_worker_model": "custom-worker",
        "github_repo": "acme/legacy-app",
        "github_board": {
            "require_issue_binding": False,
            "area_labels": [{"name": "area:core", "color": "0052cc"}],
        },
        "peer_swarms": [],
        "topology": {
            "enforce_topology_hook": False,
            "max_parallel_l1": 3,
        },
        "safety_rails": {
            "block_force_push": False,
            "max_staged_blob_mb": 0,
            "forbidden_path_patterns": [r"\.secret$"],
        },
    }
    _write_json(ops / "ORG_CONFIG.json", legacy_cfg)

    mode = "junction" if os.name == "nt" else "symlink"
    assert _run_cli("install", "--mode", mode, "--target", str(plugins_dir / "fractalpus")).returncode == 0

    proc = _run_cli(
        "upgrade",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)

    assert data["changed"] is True
    assert data["plugin_refresh"]["status"] == "up_to_date"
    assert data["plugin_refresh"]["changed"] is False
    assert data["config"]["status"] == "migrated"
    assert data["config"]["legacy_preserved"] is True
    assert (ops / "ORG_CONFIG.json").is_file(), "ORG_CONFIG.json must stay intact without --migrate-legacy"

    modern = json.loads((ops / "fractalpus.json").read_text(encoding="utf-8"))
    assert modern["schema_version"] == "1.0"
    assert modern["org_name"] == "LegacyOrg"
    assert modern["models"]["l0"] == "custom-l0"
    assert modern["models"]["l1"] == "custom-l1"
    assert modern["models"]["l2"] == "custom-l2"
    assert modern["models"]["worker"] == "custom-worker"
    assert modern["github"]["repo"] == "acme/legacy-app"
    # Falsy overrides must survive migration verbatim
    assert modern["github"]["enforce_issue_binding"] is False
    assert modern["github"]["peer_swarms"] == []
    assert modern["github"]["area_labels"] == [{"name": "area:core", "color": "0052cc"}]
    assert modern["topology"]["enforce_topology_hook"] is False
    assert modern["topology"]["max_parallel_l1"] == 3
    assert modern["safety_rails"]["block_force_push"] is False
    assert modern["safety_rails"]["max_staged_blob_mb"] == 0
    assert modern["safety_rails"]["forbidden_path_patterns"] == [r"\.secret$"]
    # Flat legacy keys removed from modern config
    for flat_key in ("default_l0_model", "github_repo", "github_board", "peer_swarms"):
        assert flat_key not in modern


def test_upgrade_dry_run_makes_zero_filesystem_changes(tmp_path: Path) -> None:
    repo = tmp_path / "dry_run_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    # Init first so AGENTS.md has v1.0 boilerplate header
    assert _run_cli("init", str(repo), "--project", "DryApp").returncode == 0
    (ops / "fractalpus.json").unlink()
    _write_json(ops / "ORG_CONFIG.json", {"schema_version": "0.9", "github_repo": "acme/dry"})

    before_repo = _snapshot_tree(repo)
    before_plugins = _snapshot_tree(plugins_dir)

    proc = _run_cli(
        "upgrade",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--dry-run",
        "--migrate-legacy",
        "--json",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)

    assert data["dry_run"] is True
    assert data["changed"] is True
    assert data["plugin_refresh"]["status"] == "planned_install"
    assert data["config"]["status"] == "migrated"
    assert data["agents_md"]["status"] == "updated"
    assert any(a.startswith("[dry-run] ") for a in data["actions"])

    assert _snapshot_tree(repo) == before_repo
    assert _snapshot_tree(plugins_dir) == before_plugins
    assert not (ops / "fractalpus.json").exists()
    assert not (ops / "ORG_CONFIG.json.migrated.bak").exists()
    assert not (plugins_dir / "fractalpus").exists()


def test_upgrade_migrate_legacy_archives_and_is_idempotent(tmp_path: Path) -> None:
    repo = tmp_path / "archive_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    mode = "junction" if os.name == "nt" else "symlink"
    assert _run_cli("install", "--mode", mode, "--target", str(plugins_dir / "fractalpus")).returncode == 0
    assert _run_cli("init", str(repo), "--project", "ArchiveApp").returncode == 0

    # Customize modern config and place a legacy ORG_CONFIG.json with an extra key
    modern = json.loads((ops / "fractalpus.json").read_text(encoding="utf-8"))
    modern["models"]["l1"] = "keep-modern-l1"
    _write_json(ops / "fractalpus.json", modern)
    _write_json(
        ops / "ORG_CONFIG.json",
        {
            "default_l1_model": "stale-legacy-l1",
            "legacy_only_flag": True,
            "forbidden_path_patterns": [r"\.pem$"],
        },
    )

    first = json.loads(
        _run_cli(
            "upgrade",
            "--repo",
            str(repo),
            "--plugins-dir",
            str(plugins_dir),
            "--migrate-legacy",
            "--json",
        ).stdout
    )
    assert first["changed"] is True
    assert first["config"]["legacy_preserved"] is False
    assert not (ops / "ORG_CONFIG.json").exists()
    bak_path = ops / "ORG_CONFIG.json.migrated.bak"
    assert bak_path.is_file()

    updated = json.loads((ops / "fractalpus.json").read_text(encoding="utf-8"))
    # Existing modern value wins over legacy
    assert updated["models"]["l1"] == "keep-modern-l1"
    # Missing key from legacy is merged additively
    assert updated["legacy_only_flag"] is True

    # 2nd run is strictly idempotent: changed == False everywhere
    second_proc = _run_cli(
        "upgrade",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--migrate-legacy",
        "--json",
    )
    assert second_proc.returncode == 0, second_proc.stderr
    second = json.loads(second_proc.stdout)
    assert second["changed"] is False
    assert second["plugin_refresh"]["status"] == "up_to_date"
    assert second["plugin_refresh"]["changed"] is False
    assert second["config"]["status"] == "unchanged"
    assert second["config"]["changed"] is False
    assert second["agents_md"]["status"] == "unchanged"
    assert second["agents_md"]["changed"] is False


def test_upgrade_agents_md_managed_block_preserves_custom_rules(tmp_path: Path) -> None:
    repo = tmp_path / "agents_repo"
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    mode = "junction" if os.name == "nt" else "symlink"
    assert _run_cli("install", "--mode", mode, "--target", str(plugins_dir / "fractalpus")).returncode == 0
    assert _run_cli("init", str(repo), "--project", "RulesApp").returncode == 0

    custom_rules = (
        "## 3. Project-Specific Rules\n"
        "- Always run `pytest -q` before opening a PR.\n"
        "- Keep API latency under 50ms p99.\n"
        "- Exact custom unicode: α -> β (preserved verbatim!)\n"
    )
    agents_path = repo / "AGENTS.md"
    initial = agents_path.read_text(encoding="utf-8")
    head, _sep, _tail = initial.partition("## 3. Project-Specific Rules")
    # Build a legacy v1.0 AGENTS.md fixture (no managed markers, ## 1. / ## 2. headings).
    head = (
        head.replace("<!-- FRACTALPUS:MANAGED:START -->\n", "")
        .replace("<!-- FRACTALPUS:MANAGED:END -->\n", "")
        .replace("### Model Tiers & Org Routing", "## 1. Model Tiers & Org Routing")
        .replace("### Core Engineering Laws", "## 2. Core Engineering Laws")
    )
    # Drop any extra lines between Workers and ## 2. Core Engineering Laws that v1.0 did not have.
    head = re.sub(
        r"(- \*\*Workers \(`[^`\n]*`\):\*\* [^\n]+\n).*?(## 2\. Core Engineering Laws\n)",
        r"\1\n\2",
        head,
        flags=re.DOTALL,
    )
    agents_path.write_text(head + custom_rules, encoding="utf-8")

    # 1st upgrade wraps v1.0 header in managed markers
    r1 = json.loads(
        _run_cli("upgrade", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json").stdout
    )
    assert r1["agents_md"]["status"] == "updated"
    assert r1["agents_md"]["mode"] == "wrapped_v1_header"
    after1 = agents_path.read_text(encoding="utf-8")
    assert "<!-- FRACTALPUS:MANAGED:START -->" in after1
    assert "<!-- FRACTALPUS:MANAGED:END -->" in after1
    assert after1.startswith("# RulesApp — Project Cartridge (`AGENTS.md`)\n\n")
    assert after1.endswith(custom_rules)

    # 2nd upgrade is idempotent
    r2 = json.loads(
        _run_cli("upgrade", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json").stdout
    )
    assert r2["agents_md"]["status"] == "unchanged"
    assert r2["agents_md"]["changed"] is False
    assert r2["changed"] is False

    # Updating model tier in config updates ONLY managed block and preserves custom rules verbatim
    assert _run_cli("models", "set", "--repo", str(repo), "--l1", "new-l1-tier").returncode == 0
    r3 = json.loads(
        _run_cli("upgrade", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json").stdout
    )
    assert r3["agents_md"]["status"] == "updated"
    assert r3["agents_md"]["mode"] == "markers_present"
    after3 = agents_path.read_text(encoding="utf-8")
    assert "new-l1-tier" in after3
    assert after3.endswith(custom_rules)

    # Malformed duplicate markers fail cleanly with non-zero exit code and do not clobber file
    broken = after3 + "\n<!-- FRACTALPUS:MANAGED:START -->\n"
    agents_path.write_text(broken, encoding="utf-8")
    r_bad = _run_cli("upgrade", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json")
    assert r_bad.returncode == 1
    bad_data = json.loads(r_bad.stdout)
    assert bad_data["agents_md"]["status"] == "error"
    assert agents_path.read_text(encoding="utf-8") == broken


def test_upgrade_refreshes_copy_vs_live_link_and_reports_legacy_plugins(tmp_path: Path) -> None:
    repo = tmp_path / "plugin_refresh_repo"
    repo.mkdir()
    plugins_dir = tmp_path / "plugins"
    dst = plugins_dir / "fractalpus"

    # Install as static copy with a stale file and downgraded version
    assert _run_cli("install", "--mode", "copy", "--target", str(dst)).returncode == 0
    stale_file = dst / "stale_marker.txt"
    stale_file.write_text("remove-on-upgrade\n", encoding="utf-8")
    meta_path = dst / "plugin.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["version"] = "0.5.0"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")

    # Place conflicting legacy plugin alongside fractalpus
    legacy = plugins_dir / "megaultraswarm"
    legacy.mkdir()
    _write_json(legacy / "plugin.json", {"name": "megaultraswarm", "version": "0.9.0"})

    # Upgrade with --mode copy refreshes the copy and reports legacy cutover steps
    proc = _run_cli(
        "upgrade",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--mode",
        "copy",
        "--json",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["plugin_refresh"]["status"] == "refreshed"
    assert data["plugin_refresh"]["changed"] is True
    assert data["plugin_refresh"]["version_before"] == "0.5.0"
    assert data["plugin_refresh"]["version_after"] == fractalpus_cli.get_plugin_version(REPO_ROOT)
    assert not stale_file.exists()
    assert len(data["legacy_plugins"]) == 1
    assert data["legacy_plugins"][0]["name"] == "megaultraswarm"
    assert data["legacy_plugins"][0]["cutover_steps"]

    # Human-readable output also renders summary & cutover guidance
    human = _run_cli(
        "upgrade",
        "--repo",
        str(repo),
        "--plugins-dir",
        str(plugins_dir),
        "--dry-run",
    )
    assert human.returncode == 0
    assert "Fractalpus Upgrade (dry-run):" in human.stdout
    assert "megaultraswarm" in human.stdout

    # Default upgrade without --mode preserves existing copy mode (Wave 6E)
    preserved_res = json.loads(
        _run_cli("upgrade", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json").stdout
    )
    assert preserved_res["plugin_refresh"]["status"] == "refreshed"
    assert preserved_res["plugin_refresh"]["install_mode_after"] == "copy"

    # Explicit --mode link upgrades copy -> live link; next run is up_to_date
    linked_res = json.loads(
        _run_cli(
            "upgrade",
            "--repo",
            str(repo),
            "--plugins-dir",
            str(plugins_dir),
            "--mode",
            "link",
            "--json",
        ).stdout
    )
    assert linked_res["plugin_refresh"]["status"] == "refreshed"
    if os.name == "nt":
        assert linked_res["plugin_refresh"]["install_mode_after"] in ("symlink", "junction")
    else:
        assert linked_res["plugin_refresh"]["install_mode_after"] == "symlink"

    noop_res = json.loads(
        _run_cli("upgrade", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json").stdout
    )
    assert noop_res["plugin_refresh"]["status"] == "up_to_date"
    assert noop_res["plugin_refresh"]["changed"] is False


# ---------------------------------------------------------------------------
# Issue #7: `.ops/fractalpus.local.json`, guided `init`, and `doctor` checks
# ---------------------------------------------------------------------------


def test_six_layer_config_precedence_with_local_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import config_loader  # noqa: E402

    repo = tmp_path / "precedence_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)

    user_cfg = tmp_path / "user_config.json"
    explicit_cfg = tmp_path / "explicit_config.json"

    _write_json(user_cfg, {"paths": {"worktree_root": "USER_WT", "shifts_dir": "USER_SHIFTS"}})
    _write_json(
        ops / "ORG_CONFIG.json",
        {"worktree_root": "ORG_LEGACY_WT", "paths": {"ops_runtime_dir": "ORG_OPS"}},
    )
    _write_json(
        ops / "fractalpus.json",
        {
            "paths": {
                "worktree_root": "REPO_WT",
                "ops_runtime_dir": "REPO_OPS",
                "shifts_dir": "REPO_SHIFTS",
            },
            "antigravity_project_id": "proj-repo",
        },
    )
    # Local override uses both nested keys and flat legacy key
    _write_json(
        ops / "fractalpus.local.json",
        {
            "paths": {"worktree_root": "LOCAL_WT"},
            "ops_runtime_dir": "LOCAL_FLAT_OPS",
            "antigravity_project_id": "proj-local",
        },
    )

    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_WORKTREE_ROOT", raising=False)
    monkeypatch.delenv("FRACTALPUS_OPS_RUNTIME_DIR", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)

    # Layer 4 (fractalpus.local.json) overrides Layer 3 (fractalpus.json) and Layer 2 (user_cfg)
    cfg4 = config_loader.load_config(cwd=repo, plugin_root=REPO_ROOT)
    assert cfg4["paths"]["worktree_root"] == "LOCAL_WT"
    assert cfg4["paths"]["ops_runtime_dir"] == "LOCAL_FLAT_OPS"
    assert cfg4["paths"]["shifts_dir"] == "REPO_SHIFTS"
    assert cfg4["antigravity_project_id"] == "proj-local"

    # Layer 5 ($FRACTALPUS_CONFIG) overrides Layer 4 (fractalpus.local.json)
    _write_json(
        explicit_cfg,
        {"paths": {"worktree_root": "EXPLICIT_WT"}, "antigravity_project_id": "proj-explicit"},
    )
    monkeypatch.setenv("FRACTALPUS_CONFIG", str(explicit_cfg))
    cfg5 = config_loader.load_config(cwd=repo, plugin_root=REPO_ROOT)
    assert cfg5["paths"]["worktree_root"] == "EXPLICIT_WT"
    assert cfg5["paths"]["ops_runtime_dir"] == "LOCAL_FLAT_OPS"
    assert cfg5["antigravity_project_id"] == "proj-explicit"

    # Layer 6 (env vars) overrides Layer 5 ($FRACTALPUS_CONFIG)
    monkeypatch.setenv("FRACTALPUS_WORKTREE_ROOT", "ENV_WT")
    monkeypatch.setenv("ANTIGRAVITY_PROJECT_ID", "proj-env")
    cfg6 = config_loader.load_config(cwd=repo, plugin_root=REPO_ROOT)
    assert cfg6["paths"]["worktree_root"] == "ENV_WT"
    assert cfg6["antigravity_project_id"] == "proj-env"


def test_init_guided_flags_keep_local_paths_out_of_committed_config(tmp_path: Path) -> None:
    repo = tmp_path / "guided_repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/other/autodetected.git"],
        check=True,
        capture_output=True,
    )

    tmp_wt = tmp_path / "wt_root"
    tmp_ops = tmp_path / "ops_root"

    proc = _run_cli(
        "init",
        str(repo),
        "--github-repo",
        "acme/demo",
        "--worktree-root",
        str(tmp_wt),
        "--ops-runtime-dir",
        str(tmp_ops),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    committed = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    local_cfg = json.loads((repo / ".ops" / "fractalpus.local.json").read_text(encoding="utf-8"))

    # --github-repo overrides auto-detected git remote in .ops/fractalpus.json
    assert committed["github"]["repo"] == "acme/demo"
    # Machine-local paths MUST NOT leak into committed .ops/fractalpus.json
    assert committed["paths"]["worktree_root"] == ""
    assert committed["paths"]["ops_runtime_dir"] == ""
    assert str(tmp_wt) not in json.dumps(committed)
    assert str(tmp_ops) not in json.dumps(committed)

    # Machine-local paths written ONLY to .ops/fractalpus.local.json
    assert local_cfg["paths"]["worktree_root"] == str(tmp_wt)
    assert local_cfg["paths"]["ops_runtime_dir"] == str(tmp_ops)

    # Re-running without --force deep-merges into existing .ops/fractalpus.local.json
    local_cfg["antigravity_project_id"] = "keep-me-project-id"
    _write_json(repo / ".ops" / "fractalpus.local.json", local_cfg)
    tmp_wt_2 = tmp_path / "wt_root_2"
    proc2 = _run_cli("init", str(repo), "--worktree-root", str(tmp_wt_2))
    assert proc2.returncode == 0, proc2.stdout + proc2.stderr
    merged_local = json.loads((repo / ".ops" / "fractalpus.local.json").read_text(encoding="utf-8"))
    assert merged_local["paths"]["worktree_root"] == str(tmp_wt_2)
    assert merged_local["paths"]["ops_runtime_dir"] == str(tmp_ops)
    assert merged_local["antigravity_project_id"] == "keep-me-project-id"


def test_init_interactive_monkeypatch_and_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Monkeypatched builtins.input
    repo1 = tmp_path / "interactive_mp"
    wt1 = str(tmp_path / "wt_mp")
    ops1 = str(tmp_path / "ops_mp")
    answers = iter(["WizardApp", "Wizard mission text", "acme/wizard", wt1, ops1, "balanced"])
    monkeypatch.setenv("FRACTALPUS_ROOT", str(REPO_ROOT))
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))

    rc = fractalpus_cli.main(["init", str(repo1), "--interactive"])
    assert rc == 0
    cfg1 = json.loads((repo1 / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    loc1 = json.loads((repo1 / ".ops" / "fractalpus.local.json").read_text(encoding="utf-8"))
    assert cfg1["github"]["repo"] == "acme/wizard"
    # Preset's portable repo-relative default stays intact; machine-local wt1/ops1 MUST NOT leak into committed config
    assert wt1 not in json.dumps(cfg1)
    assert ops1 not in json.dumps(cfg1)
    assert loc1["paths"]["worktree_root"] == wt1
    assert loc1["paths"]["ops_runtime_dir"] == ops1
    assert "WizardApp" in (repo1 / "AGENTS.md").read_text(encoding="utf-8")

    # 2. Subprocess piped stdin (tests non-TTY interactive input & EOF fallback)
    repo2 = tmp_path / "interactive_sub"
    env = dict(os.environ)
    env["FRACTALPUS_ROOT"] = str(REPO_ROOT)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    wt2 = str(tmp_path / "wt_sub")
    stdin_payload = f"SubApp\nSub mission\nacme/sub\n{wt2}\n\n\n"
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "fractalpus_cli.py"), "init", str(repo2), "--interactive"],
        env=env,
        input=stdin_payload,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    cfg2 = json.loads((repo2 / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    loc2 = json.loads((repo2 / ".ops" / "fractalpus.local.json").read_text(encoding="utf-8"))
    assert cfg2["github"]["repo"] == "acme/sub"
    assert loc2["paths"]["worktree_root"] == wt2
    assert "ops_runtime_dir" not in loc2["paths"]

    # 3. Immediate EOF falls back gracefully to defaults
    repo3 = tmp_path / "interactive_eof"
    proc_eof = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "fractalpus_cli.py"), "init", str(repo3), "--interactive"],
        env=env,
        input="",
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_eof.returncode == 0, proc_eof.stdout + proc_eof.stderr
    assert (repo3 / ".ops" / "fractalpus.json").is_file()
    assert not (repo3 / ".ops" / "fractalpus.local.json").exists()


def test_doctor_plugin_conflicts_and_local_config_validation(tmp_path: Path) -> None:
    repo = tmp_path / "doctor_repo"
    assert _run_cli("init", str(repo)).returncode == 0
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    _write_json(plugins_dir / "fractalpus" / "plugin.json", {"name": "fractalpus", "version": "1.0.0"})

    # Clean plugins dir -> PASS, ok=True
    clean_proc = _run_cli("doctor", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json")
    assert clean_proc.returncode == 0, clean_proc.stdout + clean_proc.stderr
    clean_data = json.loads(clean_proc.stdout)
    assert clean_data["ok"] is True
    clean_by_name = {c["name"]: c for c in clean_data["checks"]}
    assert clean_by_name["plugin_conflicts"]["status"] == "PASS"
    assert "local_config" not in clean_by_name

    # Valid local config -> local_config PASS; coexisting megaultraswarm -> plugin_conflicts WARN (ok stays True!)
    _write_json(repo / ".ops" / "fractalpus.local.json", {"paths": {"worktree_root": "wt"}})
    _write_json(plugins_dir / "megaultraswarm" / "plugin.json", {"name": "megaultraswarm", "version": "0.9.0"})

    warn_proc = _run_cli("doctor", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json")
    assert warn_proc.returncode == 0, warn_proc.stdout + warn_proc.stderr
    warn_data = json.loads(warn_proc.stdout)
    assert warn_data["ok"] is True
    warn_by_name = {c["name"]: c for c in warn_data["checks"]}
    assert warn_by_name["local_config"]["status"] == "PASS"
    assert warn_by_name["plugin_conflicts"]["status"] == "WARN"
    assert "megaultraswarm" in warn_by_name["plugin_conflicts"]["detail"]
    assert "fractalpus upgrade --migrate-legacy" in warn_by_name["plugin_conflicts"]["detail"]

    # Invalid local config JSON -> local_config FAIL, ok=False, exit code 1
    (repo / ".ops" / "fractalpus.local.json").write_text("{not-valid-json", encoding="utf-8")
    fail_proc = _run_cli("doctor", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json")
    assert fail_proc.returncode == 1
    fail_data = json.loads(fail_proc.stdout)
    assert fail_data["ok"] is False
    fail_by_name = {c["name"]: c for c in fail_data["checks"]}
    assert fail_by_name["local_config"]["status"] == "FAIL"
