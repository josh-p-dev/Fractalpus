"""Wave 6F regression tests for P0/P1 installer, CLI, ban-policy, BOM, and __main__ fixes (#107)."""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import fractalpus_cli  # noqa: E402


def _make_plugin_dir(root: Path, *, name: str = "fractalpus", version: str = "1.3.0") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": name, "version": version}, indent=2) + "\n",
        encoding="utf-8",
    )
    (root / "payload.txt").write_text(f"payload-{version}\n", encoding="utf-8")
    return root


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


def _list_temp_siblings(parent: Path, base_name: str) -> list[Path]:
    if not parent.is_dir():
        return []
    return [
        p
        for p in parent.iterdir()
        if p.name.startswith(f".{base_name}.staging-") or p.name.startswith(f".{base_name}.backup-")
    ]


# ---------------------------------------------------------------------------
# P0-1: Unmanaged directory data-loss prevention
# ---------------------------------------------------------------------------


def test_p0_1_refuses_deleting_unmanaged_dir_without_plugin_json(tmp_path: Path) -> None:
    src = _make_plugin_dir(tmp_path / "src_plugin")
    plugins_dir = tmp_path / "plugins"
    unmanaged = plugins_dir / "fractalpus"
    unmanaged.mkdir(parents=True)
    user_file = unmanaged / "USER_DATA.txt"
    user_file.write_text("precious user data\n", encoding="utf-8")

    # _remove_install_target refuses unmanaged dir
    with pytest.raises(PermissionError, match="unmanaged"):
        fractalpus_cli._remove_install_target(unmanaged)
    assert user_file.is_file()
    assert user_file.read_text(encoding="utf-8") == "precious user data\n"

    # _install_plugin_target refuses unmanaged dir even with force=True
    ok, actual_mode, msg = fractalpus_cli._install_plugin_target(src, unmanaged, "copy", force=True)
    assert ok is False
    assert actual_mode == "error"
    assert "unmanaged" in msg.lower()
    assert user_file.is_file()
    assert _list_temp_siblings(plugins_dir, "fractalpus") == []

    # _refresh_plugin_install refuses unmanaged dir (both live and dry-run)
    for dry_run in (True, False):
        rep = fractalpus_cli._refresh_plugin_install(
            plugin_root=src,
            plugins_dir=plugins_dir,
            mode="copy",
            dry_run=dry_run,
        )
        assert rep["status"] == "error"
        assert rep["changed"] is False
        assert "unmanaged" in rep["reason"].lower()
        assert user_file.is_file()

    # CLI subprocess also exits non-zero and preserves USER_DATA.txt
    proc = _run_cli("install", "--mode", "copy", "--target", str(unmanaged), "--force")
    assert proc.returncode == 1
    assert "unmanaged" in proc.stderr.lower()
    assert user_file.is_file()


def test_p0_1_refuses_dir_with_wrong_plugin_name_and_accepts_marker(tmp_path: Path) -> None:
    src = _make_plugin_dir(tmp_path / "src_plugin", version="2.0.0")
    plugins_dir = tmp_path / "plugins"
    other = _make_plugin_dir(plugins_dir / "fractalpus", name="unrelated-plugin", version="1.0.0")
    sentinel = other / "KEEP.txt"
    sentinel.write_text("keep\n", encoding="utf-8")

    ok, _mode, msg = fractalpus_cli._install_plugin_target(src, other, "copy", force=True)
    assert ok is False
    assert "unmanaged" in msg.lower()
    assert sentinel.is_file()

    # Adding explicit .fractalpus-managed marker allows managed replacement
    (other / fractalpus_cli._INSTALL_MARKER_FILE).write_text("managed\n", encoding="utf-8")
    ok2, mode2, _msg2 = fractalpus_cli._install_plugin_target(src, other, "copy", force=True)
    assert ok2 is True
    assert mode2 == "copy"
    assert not sentinel.exists()
    assert (other / "payload.txt").read_text(encoding="utf-8") == "payload-2.0.0\n"


# ---------------------------------------------------------------------------
# P0-2: Bidirectional src/dst containment prevention
# ---------------------------------------------------------------------------


def test_p0_2_rejects_overlapping_src_and_dst_both_directions(tmp_path: Path) -> None:
    # Direction 1: src inside dst (previously deleted nested src before failing!)
    dst_outer = _make_plugin_dir(tmp_path / "case1" / "fractalpus", version="1.0.0")
    nested_src = _make_plugin_dir(dst_outer / "src", version="2.0.0")
    nested_file = nested_src / "payload.txt"

    ok1, mode1, msg1 = fractalpus_cli._install_plugin_target(nested_src, dst_outer, "copy", force=True)
    assert ok1 is False
    assert mode1 == "error"
    assert "inside" in msg1.lower()
    assert nested_file.is_file()
    assert (dst_outer / "payload.txt").is_file()

    # Direction 2: dst inside src (must not even create intermediate parent dirs inside src!)
    src_outer = _make_plugin_dir(tmp_path / "case2" / "fractalpus_src", version="1.0.0")
    nested_dst = src_outer / "deep" / "nested" / "dst"

    ok2, mode2, msg2 = fractalpus_cli._install_plugin_target(src_outer, nested_dst, "copy", force=True)
    assert ok2 is False
    assert mode2 == "error"
    assert "inside" in msg2.lower()
    assert not (src_outer / "deep").exists()
    assert (src_outer / "payload.txt").is_file()

    # Equal path rejected
    ok3, mode3, msg3 = fractalpus_cli._install_plugin_target(src_outer, src_outer, "copy", force=True)
    assert ok3 is False
    assert mode3 == "error"
    assert "source root itself" in msg3.lower()


# ---------------------------------------------------------------------------
# P1-A1: Atomic staging, rollback, read-only cleanup, WinError 32, ignore list
# ---------------------------------------------------------------------------


def test_p1_a1_preserves_dst_when_staged_copy_missing_plugin_json(tmp_path: Path) -> None:
    src = tmp_path / "broken_src"
    src.mkdir()
    (src / "orphan.txt").write_text("oops\n", encoding="utf-8")

    dst = _make_plugin_dir(tmp_path / "plugins" / "fractalpus", version="1.0.0")
    ok, mode, msg = fractalpus_cli._install_plugin_target(src, dst, "copy", force=True)
    assert ok is False
    assert mode == "error"
    assert "plugin.json" in msg
    assert (dst / "payload.txt").read_text(encoding="utf-8") == "payload-1.0.0\n"
    assert _list_temp_siblings(dst.parent, dst.name) == []


def test_p1_a1_preserves_dst_on_copytree_failure_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _make_plugin_dir(tmp_path / "src", version="2.0.0")
    dst = _make_plugin_dir(tmp_path / "plugins" / "fractalpus", version="1.0.0")

    # Failure mid-copytree preserves existing dst and cleans staging dir
    def _boom_copytree(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("simulated disk full")

    monkeypatch.setattr(shutil, "copytree", _boom_copytree)
    with pytest.raises(OSError, match="simulated disk full"):
        fractalpus_cli._install_plugin_target(src, dst, "copy", force=True)
    assert (dst / "payload.txt").read_text(encoding="utf-8") == "payload-1.0.0\n"
    assert _list_temp_siblings(dst.parent, dst.name) == []

    # Failure during staged->dst rename rolls back backup->dst
    monkeypatch.undo()
    real_rename = os.rename
    calls = {"count": 0}

    def _fail_second_rename(old: os.PathLike[str] | str, new: os.PathLike[str] | str) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError(18, "simulated cross-device swap failure")
        real_rename(old, new)

    monkeypatch.setattr(os, "rename", _fail_second_rename)
    ok, mode, msg = fractalpus_cli._install_plugin_target(src, dst, "copy", force=True)
    assert ok is False
    assert mode == "error"
    assert "rolled back" in msg.lower()
    assert (dst / "payload.txt").read_text(encoding="utf-8") == "payload-1.0.0\n"
    assert _list_temp_siblings(dst.parent, dst.name) == []


def test_p1_a1_winerror_32_falls_back_to_in_place_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _make_plugin_dir(tmp_path / "src", version="2.0.0")
    dst = _make_plugin_dir(tmp_path / "plugins" / "fractalpus", version="1.0.0")

    def _locked_rename(_old: os.PathLike[str] | str, _new: os.PathLike[str] | str) -> None:
        exc = PermissionError("being used by another process")
        exc.winerror = 32  # type: ignore[attr-defined]
        raise exc

    monkeypatch.setattr(os, "rename", _locked_rename)
    ok, mode, msg = fractalpus_cli._install_plugin_target(src, dst, "copy", force=True)
    assert ok is True
    assert mode == "copy"
    assert "in-place fallback" in msg.lower()
    assert (dst / "payload.txt").read_text(encoding="utf-8") == "payload-2.0.0\n"
    assert _list_temp_siblings(dst.parent, dst.name) == []


def test_p1_a1_readonly_files_removed_on_force_replace(tmp_path: Path) -> None:
    src = _make_plugin_dir(tmp_path / "src", version="2.0.0")
    dst = _make_plugin_dir(tmp_path / "plugins" / "fractalpus", version="1.0.0")
    ro_file = dst / "readonly_old.txt"
    ro_file.write_text("locked-ro\n", encoding="utf-8")
    os.chmod(ro_file, stat.S_IREAD)

    ok, mode, _msg = fractalpus_cli._install_plugin_target(src, dst, "copy", force=True)
    assert ok is True
    assert mode == "copy"
    assert not ro_file.exists()
    assert (dst / "payload.txt").read_text(encoding="utf-8") == "payload-2.0.0\n"


def test_p1_a1_copy_excludes_runtime_and_build_artifacts(tmp_path: Path) -> None:
    src = _make_plugin_dir(tmp_path / "src", version="1.5.0")
    excluded_dirs = (
        ".git",
        ".ops",
        "dist",
        "build",
        "node_modules",
        ".tmp",
        "__pycache__",
        ".pytest_cache",
        "venv",
        ".venv",
    )
    for d in excluded_dirs:
        p = src / d
        p.mkdir(parents=True)
        (p / "junk.txt").write_text("exclude me\n", encoding="utf-8")
    for fname in ("a.pyc", "b.pyo", "c.pyd", "d.tmp"):
        (src / fname).write_text("exclude\n", encoding="utf-8")

    dst = tmp_path / "plugins" / "fractalpus"
    ok, mode, _msg = fractalpus_cli._install_plugin_target(src, dst, "copy", force=True)
    assert ok is True
    assert mode == "copy"
    assert (dst / "plugin.json").is_file()
    for d in excluded_dirs:
        assert not (dst / d).exists(), f"excluded directory leaked into install: {d}"
    for fname in ("a.pyc", "b.pyo", "c.pyd", "d.tmp"):
        assert not (dst / fname).exists(), f"excluded file leaked into install: {fname}"


# ---------------------------------------------------------------------------
# P1-A2: Honor explicit --mode copy on live symlink/junction
# ---------------------------------------------------------------------------


def test_p1_a2_explicit_mode_copy_replaces_live_link(tmp_path: Path) -> None:
    src = _make_plugin_dir(tmp_path / "src_root", version="1.3.0")
    plugins_dir = tmp_path / "plugins"
    dst = plugins_dir / "fractalpus"

    init_mode = "junction" if os.name == "nt" else "symlink"
    ok, actual, _msg = fractalpus_cli._install_plugin_target(src, dst, init_mode, force=False)
    assert ok is True
    assert actual == init_mode

    # Default --mode link remains up_to_date
    noop = fractalpus_cli._refresh_plugin_install(
        plugin_root=src,
        plugins_dir=plugins_dir,
        mode="link",
        dry_run=False,
    )
    assert noop["status"] == "up_to_date"
    assert noop["changed"] is False

    # Explicit --mode copy replaces the live link with a real directory copy
    rep = fractalpus_cli._refresh_plugin_install(
        plugin_root=src,
        plugins_dir=plugins_dir,
        mode="copy",
        dry_run=False,
    )
    assert rep["status"] == "refreshed"
    assert rep["changed"] is True
    assert rep["install_mode_after"] == "copy"
    assert fractalpus_cli._detect_install_mode(dst) == "copy"
    assert not dst.is_symlink()
    assert not fractalpus_cli._is_junction(dst)
    assert (src / "payload.txt").is_file(), "source root must remain intact after replacing link"


# ---------------------------------------------------------------------------
# P1-A4: cmd_models_set merges env + plugin + user bans
# ---------------------------------------------------------------------------


def test_p1_a4_models_set_merges_env_plugin_and_user_bans(tmp_path: Path) -> None:
    user_cfg = tmp_path / "user_config.json"
    user_cfg.write_text(
        json.dumps({"banned_models": {"universal_substrings": ["user-banned"]}}),
        encoding="utf-8",
    )
    target_cfg = tmp_path / "repo_fractalpus.json"
    initial = {
        "models": {"l1": "gemini-4-neon-medium"},
        "banned_models": {"universal_substrings": []},
    }
    target_cfg.write_text(json.dumps(initial), encoding="utf-8")

    env = {
        "FRACTALPUS_USER_CONFIG": str(user_cfg),
        "FRACTALPUS_BANNED_MODELS": "env-forbidden",
    }

    # Env ban enforced even though target config has empty banned_models dict
    p_env = _run_cli("models", "set", "--config", str(target_cfg), "--l1", "env-forbidden-v1", env_extra=env)
    assert p_env.returncode == 1
    assert "env-forbidden" in p_env.stderr.lower()

    # User config ban enforced
    p_user = _run_cli("models", "set", "--config", str(target_cfg), "--l1", "user-banned-v2", env_extra=env)
    assert p_user.returncode == 1
    assert "user-banned" in p_user.stderr.lower()

    # Plugin default ban enforced (claude)
    p_plug = _run_cli("models", "set", "--config", str(target_cfg), "--l1", "claude-3-opus", env_extra=env)
    assert p_plug.returncode == 1
    assert "claude" in p_plug.stderr.lower()

    # --clear-bans still cannot bypass FRACTALPUS_BANNED_MODELS
    p_clear = _run_cli(
        "models",
        "set",
        "--config",
        str(target_cfg),
        "--clear-bans",
        "--l1",
        "env-forbidden-v9",
        env_extra=env,
    )
    assert p_clear.returncode == 1
    assert "env-forbidden" in p_clear.stderr.lower()

    # Target file remained untouched
    assert json.loads(target_cfg.read_text(encoding="utf-8")) == initial


# ---------------------------------------------------------------------------
# P1-A5: _read_json supports UTF-8 BOM (utf-8-sig)
# ---------------------------------------------------------------------------


def test_p1_a5_read_json_handles_utf8_bom(tmp_path: Path) -> None:
    bom_file = tmp_path / "bom.json"
    bom_file.write_bytes(b"\xef\xbb\xbf" + json.dumps({"name": "fractalpus", "version": "1.3.0"}).encode("utf-8"))
    data = fractalpus_cli._read_json(bom_file)
    assert data == {"name": "fractalpus", "version": "1.3.0"}

    # _is_managed_install_target also handles BOM-prefixed plugin.json
    plugin_dir = tmp_path / "plugins" / "fractalpus"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.json").write_bytes(
        b"\xef\xbb\xbf" + json.dumps({"name": "fractalpus", "version": "1.3.0"}).encode("utf-8")
    )
    assert fractalpus_cli._is_managed_install_target(plugin_dir) is True


# ---------------------------------------------------------------------------
# Windows upgrade --from-github WinError 32 hint
# ---------------------------------------------------------------------------


def test_upgrade_from_github_winerror_32_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    monkeypatch.setattr(fractalpus_cli, "_is_windows", lambda: True)
    monkeypatch.setattr(
        fractalpus_cli,
        "_resolve_github_ref",
        lambda _slug, _ref: {"ok": True, "commit_sha": "a" * 40, "source": "mock"},
    )
    monkeypatch.setattr(
        fractalpus_cli,
        "_pip_install_from_github",
        lambda *_a, **_kw: (
            False,
            "ERROR: Could not install packages: [WinError 32] The process cannot access the file "
            "because it is being used by another process: 'C:\\\\Python\\\\Scripts\\\\fractalpus.exe'",
        ),
    )

    # Human-readable output
    rc = fractalpus_cli.main(
        ["upgrade", "--from-github", "--repo", str(repo), "--plugins-dir", str(plugins_dir)]
    )
    err_human = capsys.readouterr().err
    assert rc == 1
    assert "python -m fractalpus upgrade --from-github" in err_human

    # JSON output
    rc_json = fractalpus_cli.main(
        ["upgrade", "--from-github", "--repo", str(repo), "--plugins-dir", str(plugins_dir), "--json"]
    )
    out_json = capsys.readouterr().out
    assert rc_json == 1
    payload = json.loads(out_json)
    assert "python -m fractalpus upgrade --from-github" in payload.get("hint", "")
    assert "python -m fractalpus upgrade --from-github" in payload.get("error", "")


# ---------------------------------------------------------------------------
# python -m fractalpus --version
# ---------------------------------------------------------------------------


def test_python_m_fractalpus_version() -> None:
    expected_ver = fractalpus_cli.get_plugin_version(REPO_ROOT)
    env = dict(os.environ)
    env["FRACTALPUS_ROOT"] = str(REPO_ROOT)
    env["PLUGIN_ROOT"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "--version"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert expected_ver in proc.stdout.strip()
