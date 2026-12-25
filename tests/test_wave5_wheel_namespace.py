"""Wave 5 E2E & unit tests for collision-free `fractalpus/` namespace, self-contained wheel,
`fractalpus bus`/`board` passthrough, `upgrade --from-github`, and release.yml venv gate.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import types
import venv
import zipfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
RELEASE_YML_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from scripts import fractalpus_cli  # noqa: E402


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("FRACTALPUS_ROOT", None)
    env.pop("PLUGIN_ROOT", None)
    env.pop("PYTHONPATH", None)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _venv_binaries(venv_dir: Path) -> tuple[Path, Path]:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe", venv_dir / "Scripts" / "fractalpus.exe"
    return venv_dir / "bin" / "python", venv_dir / "bin" / "fractalpus"


@pytest.fixture(scope="module")
def isolated_wheel_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Build real wheel, install `--no-deps` into a fresh venv, and expose empty cwd."""
    if importlib.util.find_spec("build") is None:
        pytest.skip("build package not installed")

    base = tmp_path_factory.mktemp("fractalpus_wave5_venv")
    dist_dir = base / "dist"
    venv_dir = base / "venv"
    empty_cwd = base / "empty_cwd"
    empty_cwd.mkdir()

    build_proc = subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation", "--wheel", "--outdir", str(dist_dir)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert build_proc.returncode == 0, f"wheel build failed:\n{build_proc.stdout}\n{build_proc.stderr}"

    wheels = sorted(dist_dir.glob("*.whl"))
    assert len(wheels) == 1, f"Expected 1 wheel, found: {wheels}"
    wheel_path = wheels[0]

    venv.EnvBuilder(with_pip=False).create(venv_dir)
    vpy, vcli = _venv_binaries(venv_dir)

    install_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "--python",
            str(vpy),
            "install",
            "--no-deps",
            "--no-build-isolation",
            "--no-index",
            str(wheel_path),
        ],
        cwd=str(empty_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_clean_env(),
        check=False,
    )
    assert install_proc.returncode == 0, (
        f"venv pip install failed:\n{install_proc.stdout}\n{install_proc.stderr}"
    )

    return {
        "base": base,
        "wheel_path": wheel_path,
        "venv_dir": venv_dir,
        "empty_cwd": empty_cwd,
        "python": vpy,
        "cli": vcli,
    }


# ---------------------------------------------------------------------------
# 1. Real isolated-venv live end-to-end verification (zero local git clone)
# ---------------------------------------------------------------------------


def test_wheel_archive_has_zero_colliding_top_level_packages(isolated_wheel_env: dict[str, Any]) -> None:
    wheel_path: Path = isolated_wheel_env["wheel_path"]
    with zipfile.ZipFile(wheel_path, "r") as zf:
        names = [n.replace("\\", "/") for n in zf.namelist()]

    colliding = [n for n in names if n.startswith(("scripts/", "hooks/"))]
    assert colliding == [], f"Wheel leaks colliding top-level packages: {colliding}"

    with zipfile.ZipFile(wheel_path, "r") as zf:
        top_level_files = [n for n in names if n.endswith(".dist-info/top_level.txt")]
        assert len(top_level_files) == 1, f"Expected 1 top_level.txt, found: {top_level_files}"
        assert zf.read(top_level_files[0]).decode("utf-8").strip() == "fractalpus"

    for req in (
        "fractalpus/__init__.py",
        "fractalpus/_paths.py",
        "fractalpus/cli.py",
        "fractalpus/org_bus.py",
        "fractalpus/gh_board.py",
        "fractalpus/config_loader.py",
        "fractalpus/migrations.py",
        "fractalpus/hooks/__init__.py",
        "fractalpus/_plugin_root/plugin.json",
        "fractalpus/_plugin_root/hooks.json",
        "fractalpus/_plugin_root/fractalpus.config.json",
        "fractalpus/_plugin_root/scripts/org_bus.py",
        "fractalpus/_plugin_root/scripts/gh_board.py",
        "fractalpus/_plugin_root/scripts/rsi_metrics.py",
        "fractalpus/_plugin_root/hooks/fractal_topology_guard.py",
        "fractalpus/_plugin_root/assets/logo.svg",
    ):
        assert req in names, f"Missing {req!r} in wheel {wheel_path.name}"


def test_isolated_venv_namespace_isolation_and_imports(isolated_wheel_env: dict[str, Any]) -> None:
    vpy: Path = isolated_wheel_env["python"]
    empty_cwd: Path = isolated_wheel_env["empty_cwd"]
    expected_version = fractalpus_cli.get_plugin_version(REPO_ROOT)

    code = (
        "import importlib.util, json, fractalpus; "
        "from fractalpus import org_bus, gh_board, cli, config_loader, migrations; "
        "assert importlib.util.find_spec('scripts') is None, 'scripts leaked!'; "
        "assert importlib.util.find_spec('hooks') is None, 'hooks leaked!'; "
        "root = fractalpus.get_plugin_root(); "
        "assert '_plugin_root' in root.parts, f'unexpected root: {root}'; "
        "assert (root / 'plugin.json').is_file(), f'missing plugin.json under {root}'; "
        "print(json.dumps({'version': fractalpus.__version__, 'root': str(root), "
        "'has_org_bus': hasattr(org_bus, 'main'), 'has_gh_board': hasattr(gh_board, 'main')}))"
    )
    proc = subprocess.run(
        [str(vpy), "-c", code],
        cwd=str(empty_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_clean_env(),
        check=False,
    )
    assert proc.returncode == 0, f"isolated import check failed:\n{proc.stdout}\n{proc.stderr}"
    info = json.loads(proc.stdout.strip())
    assert info["version"] == expected_version
    assert info["has_org_bus"] is True
    assert info["has_gh_board"] is True


def test_isolated_venv_cli_version_bus_and_board_help(isolated_wheel_env: dict[str, Any]) -> None:
    vcli: Path = isolated_wheel_env["cli"]
    empty_cwd: Path = isolated_wheel_env["empty_cwd"]
    expected_version = fractalpus_cli.get_plugin_version(REPO_ROOT)
    env = _clean_env()

    ver_proc = subprocess.run(
        [str(vcli), "--version"],
        cwd=str(empty_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    assert ver_proc.returncode == 0, ver_proc.stderr
    assert expected_version in ver_proc.stdout

    bus_proc = subprocess.run(
        [str(vcli), "bus", "--help"],
        cwd=str(empty_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    assert bus_proc.returncode == 0, f"bus --help failed:\n{bus_proc.stdout}\n{bus_proc.stderr}"
    assert "usage:" in bus_proc.stdout.lower()

    board_proc = subprocess.run(
        [str(vcli), "board", "--help"],
        cwd=str(empty_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    assert board_proc.returncode == 0, f"board --help failed:\n{board_proc.stdout}\n{board_proc.stderr}"
    assert "usage:" in board_proc.stdout.lower()


def test_isolated_venv_copy_install_init_and_doctor_all_pass(
    isolated_wheel_env: dict[str, Any], tmp_path: Path
) -> None:
    vcli: Path = isolated_wheel_env["cli"]
    empty_cwd: Path = isolated_wheel_env["empty_cwd"]
    plugins_dir = tmp_path / "plugins"
    target = plugins_dir / "fractalpus"
    repo_dir = tmp_path / "sample_repo"
    plugins_dir.mkdir()
    repo_dir.mkdir()
    env = _clean_env()

    inst = subprocess.run(
        [str(vcli), "install", "--mode", "copy", "--target", str(target), "--force"],
        cwd=str(empty_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    assert inst.returncode == 0, f"install --mode copy failed:\n{inst.stdout}\n{inst.stderr}"

    for rel in (
        "plugin.json",
        "hooks.json",
        "fractalpus.config.json",
        "hooks/fractal_topology_guard.py",
        "hooks/session_start.py",
        "scripts/org_bus.py",
        "scripts/gh_board.py",
        "skills",
        "pcp",
        "rules",
        "templates",
        "examples",
        "assets",
    ):
        assert (target / rel).exists(), f"Missing copied plugin path: {target / rel}"

    init_proc = subprocess.run(
        [str(vcli), "init", str(repo_dir)],
        cwd=str(empty_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    assert init_proc.returncode == 0, f"init failed:\n{init_proc.stdout}\n{init_proc.stderr}"

    doc_proc = subprocess.run(
        [str(vcli), "doctor", "--repo", str(repo_dir), "--plugins-dir", str(plugins_dir), "--json"],
        cwd=str(empty_cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    assert doc_proc.returncode == 0, f"doctor failed:\n{doc_proc.stdout}\n{doc_proc.stderr}"
    report = json.loads(doc_proc.stdout)
    assert report.get("ok") is True, report

    statuses = {c["name"]: c["status"] for c in report.get("checks", [])}
    for req_check in (
        "plugin_config",
        "repo_config",
        "plugin_conflicts",
        "hooks_json",
        "topology_config",
        "topology_guard_hook",
        "core_scripts",
        "github_board",
        ".ops/MISSION.json",
        ".ops/CURRENT.md",
    ):
        assert statuses.get(req_check) == "PASS", (
            f"Expected {req_check}=PASS, got {statuses.get(req_check)!r}; all={statuses}"
        )


# ---------------------------------------------------------------------------
# 2. CLI passthrough unit tests (`fractalpus bus` & `fractalpus board`)
# ---------------------------------------------------------------------------


def test_bus_passthrough_forwarding_argv_restore_and_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    def _fake_main() -> int:
        seen.append(list(sys.argv))
        return 7

    fake_mod = types.SimpleNamespace(main=_fake_main)
    monkeypatch.setattr(
        fractalpus_cli,
        "_load_script_module",
        lambda name, plugin_root=None: fake_mod if name == "org_bus" else None,
    )
    original_argv = list(sys.argv)
    rc = fractalpus_cli.main(["bus", "validate", "--kind", "done", "--file", "DONE.json"])
    assert rc == 7
    assert seen == [["fractalpus bus", "validate", "--kind", "done", "--file", "DONE.json"]]
    assert sys.argv == original_argv


def test_bus_passthrough_system_exit_and_argv_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_main() -> int:
        raise SystemExit(3)

    fake_mod = types.SimpleNamespace(main=_fake_main)
    monkeypatch.setattr(
        fractalpus_cli,
        "_load_script_module",
        lambda name, plugin_root=None: fake_mod if name == "org_bus" else None,
    )
    original_argv = list(sys.argv)
    rc = fractalpus_cli.main(["bus", "--help"])
    assert rc == 3
    assert sys.argv == original_argv


def test_board_passthrough_forwarding_and_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    def _fake_main(argv: list[str] | None = None) -> int:
        seen.append(list(argv or []))
        return 5

    fake_mod = types.SimpleNamespace(main=_fake_main)
    monkeypatch.setattr(
        fractalpus_cli,
        "_load_script_module",
        lambda name, plugin_root=None: fake_mod if name == "gh_board" else None,
    )
    rc = fractalpus_cli.main(["board", "board", "--repo", "owner/name"])
    assert rc == 5
    assert seen == [["board", "--repo", "owner/name"]]


def test_board_passthrough_system_exit_propagation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake_main(argv: list[str] | None = None) -> int:
        raise SystemExit(2)

    fake_mod = types.SimpleNamespace(main=_fake_main)
    monkeypatch.setattr(
        fractalpus_cli,
        "_load_script_module",
        lambda name, plugin_root=None: fake_mod if name == "gh_board" else None,
    )
    rc = fractalpus_cli.main(["board", "--help"])
    assert rc == 2


# ---------------------------------------------------------------------------
# 3. `fractalpus upgrade --from-github` & `--auto-upgrade` tests
# ---------------------------------------------------------------------------


def _seed_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo_dir = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    repo_dir.mkdir()
    plugins_dir.mkdir()
    assert fractalpus_cli.main(["init", str(repo_dir)]) == 0
    return repo_dir, plugins_dir


def test_upgrade_from_github_dry_run_no_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir, plugins_dir = _seed_repo(tmp_path)
    capsys.readouterr()
    init_lock = repo_dir / ".ops" / "fractalpus.lock.json"
    if init_lock.exists():
        init_lock.unlink()
    pip_calls: list[str] = []

    monkeypatch.setattr(
        fractalpus_cli,
        "_resolve_github_ref",
        lambda repo_slug, ref, timeout=10: {"ok": True, "commit_sha": "a" * 40},
    )
    monkeypatch.setattr(
        fractalpus_cli,
        "_pip_install_from_github",
        lambda spec: (pip_calls.append(spec) or True, "ok"),
    )

    rc = fractalpus_cli.main([
        "upgrade",
        "--from-github",
        "--ref",
        "main",
        "--repo",
        str(repo_dir),
        "--plugins-dir",
        str(plugins_dir),
        "--dry-run",
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "planned_upgrade"
    assert payload["from_github"] is True
    assert payload["dry_run"] is True
    assert payload["lockfile_written"] is False
    assert pip_calls == []
    assert not (repo_dir / ".ops" / "fractalpus.lock.json").exists()
    assert not (plugins_dir / "fractalpus").exists()


def test_upgrade_from_github_live_writes_lockfile_and_passes_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir, plugins_dir = _seed_repo(tmp_path)
    capsys.readouterr()
    init_lock = repo_dir / ".ops" / "fractalpus.lock.json"
    if init_lock.exists():
        init_lock.unlink()
    pip_calls: list[str] = []

    monkeypatch.setattr(
        fractalpus_cli,
        "_resolve_github_ref",
        lambda repo_slug, ref, timeout=10: {"ok": True, "commit_sha": "b" * 40},
    )
    monkeypatch.setattr(
        fractalpus_cli,
        "_pip_install_from_github",
        lambda spec: (pip_calls.append(spec) is None, "installed"),
    )

    rc = fractalpus_cli.main([
        "upgrade",
        "--from-github",
        "--ref",
        "main",
        "--repo",
        str(repo_dir),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "upgraded"
    assert payload["lockfile_written"] is True
    assert payload["doctor"]["ok"] is True
    assert len(pip_calls) == 1
    assert "@main" in pip_calls[0]
    assert (plugins_dir / "fractalpus" / "plugin.json").is_file()

    lock_path = repo_dir / ".ops" / "fractalpus.lock.json"
    assert lock_path.is_file()
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    assert lock["schema_version"] == "1.0"
    assert lock["ref"] == "main"
    assert lock["commit_sha"] == "b" * 40
    assert lock["installed_version"] == fractalpus_cli.get_plugin_version(REPO_ROOT)
    assert lock["package_spec"] == pip_calls[0]
    assert lock["updated_utc"].endswith("Z")


def test_upgrade_auto_upgrade_alias_and_idempotent_second_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir, plugins_dir = _seed_repo(tmp_path)
    capsys.readouterr()

    monkeypatch.setattr(
        fractalpus_cli,
        "_resolve_github_ref",
        lambda repo_slug, ref, timeout=10: {"ok": True, "commit_sha": "c" * 40},
    )
    monkeypatch.setattr(
        fractalpus_cli,
        "_pip_install_from_github",
        lambda spec: (True, "installed"),
    )

    rc1 = fractalpus_cli.main([
        "upgrade",
        "--auto-upgrade",
        "--repo",
        str(repo_dir),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ])
    assert rc1 == 0
    p1 = json.loads(capsys.readouterr().out)
    assert p1["auto_upgrade"] is True
    assert p1["status"] == "upgraded"
    assert (repo_dir / ".ops" / "fractalpus.lock.json").is_file()

    rc2 = fractalpus_cli.main([
        "upgrade",
        "--auto-upgrade",
        "--repo",
        str(repo_dir),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ])
    assert rc2 == 0
    p2 = json.loads(capsys.readouterr().out)
    assert p2["status"] == "up_to_date"
    assert p2["changed"] is False


def test_upgrade_from_github_fail_closed_preserves_existing_lockfile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir, plugins_dir = _seed_repo(tmp_path)
    capsys.readouterr()

    lock_path = repo_dir / ".ops" / "fractalpus.lock.json"
    original_lock = {"schema_version": "1.0", "commit_sha": "d" * 40, "ref": "main"}
    lock_path.write_text(json.dumps(original_lock), encoding="utf-8")

    # 1. Ref resolution failure -> exit 1, lockfile unchanged
    monkeypatch.setattr(
        fractalpus_cli,
        "_resolve_github_ref",
        lambda repo_slug, ref, timeout=10: {"ok": False, "error": "network down"},
    )
    rc_ref = fractalpus_cli.main([
        "upgrade",
        "--from-github",
        "--repo",
        str(repo_dir),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ])
    assert rc_ref == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    assert json.loads(lock_path.read_text(encoding="utf-8")) == original_lock

    # 2. pip failure -> exit 1, lockfile unchanged
    monkeypatch.setattr(
        fractalpus_cli,
        "_resolve_github_ref",
        lambda repo_slug, ref, timeout=10: {"ok": True, "commit_sha": "e" * 40},
    )
    monkeypatch.setattr(
        fractalpus_cli,
        "_pip_install_from_github",
        lambda spec: (False, "pip exit 1"),
    )
    rc_pip = fractalpus_cli.main([
        "upgrade",
        "--from-github",
        "--repo",
        str(repo_dir),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ])
    assert rc_pip == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    assert json.loads(lock_path.read_text(encoding="utf-8")) == original_lock


# ---------------------------------------------------------------------------
# 4. Release workflow static assertions
# ---------------------------------------------------------------------------


def test_release_workflow_has_isolated_venv_and_anti_collision_gates() -> None:
    text = RELEASE_YML_PATH.read_text(encoding="utf-8")
    assert "::warning::" not in text
    assert "fractalpus = fractalpus.cli:main" in text
    assert 'n.startswith(("scripts/", "hooks/"))' in text
    assert "fractalpus/_plugin_root/{rel}" in text
    assert "Live isolated-venv wheel install & doctor gate" in text
    assert "find_spec('scripts') is None" in text
    assert "find_spec('hooks') is None" in text
    assert '"install", "--mode", "copy"' in text
    assert '"doctor", "--repo"' in text
    assert '"bus", "--help"' in text
    assert '"board", "--help"' in text


def test_build_wheel_cleans_stale_build_lib_and_strips_poisoned_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import base64
    import csv
    import hashlib
    import io

    from fractalpus import _build_backend

    fake_repo = tmp_path / "repo"
    (fake_repo / "build" / "lib" / "scripts").mkdir(parents=True)
    (fake_repo / "build" / "lib" / "hooks").mkdir(parents=True)
    (fake_repo / "build" / "lib" / "scripts" / "stale_leak.py").write_text("x = 1\n", encoding="utf-8")
    (fake_repo / "build" / "lib" / "hooks" / "stale_leak.py").write_text("y = 2\n", encoding="utf-8")
    (fake_repo / "scripts").mkdir(parents=True)
    (fake_repo / "scripts" / "keep_me.py").write_text("ok = True\n", encoding="utf-8")
    (fake_repo / "hooks").mkdir(parents=True)
    (fake_repo / "hooks" / "keep_hook.py").write_text("ok = True\n", encoding="utf-8")
    (fake_repo / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")

    out_dir = tmp_path / "dist"
    out_dir.mkdir()
    observed: dict[str, bool] = {}

    def _poisoned_build_wheel(
        wheel_directory: str | os.PathLike[str],
        config_settings: dict[str, Any] | None = None,
        metadata_directory: str | os.PathLike[str] | None = None,
    ) -> str:
        observed["scripts_cleaned_before_setuptools"] = not (
            fake_repo / "build" / "lib" / "scripts"
        ).exists()
        observed["hooks_cleaned_before_setuptools"] = not (
            fake_repo / "build" / "lib" / "hooks"
        ).exists()
        whl_name = "fractalpus-1.2.0-py3-none-any.whl"
        whl_path = Path(wheel_directory) / whl_name
        with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("fractalpus/__init__.py", b"__version__ = '1.2.0'\n")
            zf.writestr("scripts/stale_leak.py", b"LEAK = 1\n")
            zf.writestr("hooks/stale_leak.py", b"LEAK = 2\n")
            zf.writestr("stray_pkg/leak.py", b"LEAK = 3\n")
            zf.writestr("fractalpus-1.2.0.data/scripts/noop", b"#!/bin/sh\n")
            zf.writestr("fractalpus-1.2.0.dist-info/METADATA", b"Name: fractalpus\nVersion: 1.2.0\n")
            zf.writestr("fractalpus-1.2.0.dist-info/top_level.txt", b"fractalpus\nhooks\nscripts\n")
            zf.writestr("fractalpus-1.2.0.dist-info/RECORD", b"")
        return whl_name

    monkeypatch.setitem(sys.modules, "setuptools", None)
    monkeypatch.setitem(sys.modules, "setuptools.build_meta", None)
    monkeypatch.setattr(_build_backend, "_repo_root", lambda: fake_repo)
    monkeypatch.setattr(
        _build_backend,
        "_setuptools_backend",
        types.SimpleNamespace(build_wheel=_poisoned_build_wheel),
    )

    whl_name = _build_backend.build_wheel(out_dir)
    assert observed == {
        "scripts_cleaned_before_setuptools": True,
        "hooks_cleaned_before_setuptools": True,
    }
    # Canonical repo source dirs must never be touched.
    assert (fake_repo / "scripts" / "keep_me.py").is_file()
    assert (fake_repo / "hooks" / "keep_hook.py").is_file()

    whl_path = out_dir / whl_name
    with zipfile.ZipFile(whl_path, "r") as zf:
        names = [n.replace("\\", "/") for n in zf.namelist()]
        assert not [n for n in names if n.startswith(("scripts/", "hooks/", "stray_pkg/"))]
        assert "fractalpus/__init__.py" in names
        assert "fractalpus-1.2.0.data/scripts/noop" in names
        assert "fractalpus/_plugin_root/plugin.json" in names
        assert "fractalpus/_plugin_root/scripts/keep_me.py" in names
        assert "fractalpus/_plugin_root/hooks/keep_hook.py" in names
        assert zf.read("fractalpus-1.2.0.dist-info/top_level.txt").decode("utf-8").strip() == "fractalpus"

        record_text = zf.read("fractalpus-1.2.0.dist-info/RECORD").decode("utf-8")
        record_rows = {row[0]: (row[1], row[2]) for row in csv.reader(io.StringIO(record_text)) if row}
        assert set(record_rows) == set(names)
        for member_name in names:
            if member_name == "fractalpus-1.2.0.dist-info/RECORD":
                assert record_rows[member_name] == ("", "")
                continue
            data = zf.read(member_name)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
            assert record_rows[member_name] == (f"sha256={digest}", str(len(data)))


def test_build_wheel_creates_clean_top_level_txt_when_missing_and_editable_cleans_build_lib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fractalpus import _build_backend

    fake_repo = tmp_path / "repo"
    (fake_repo / "build" / "lib" / "scripts").mkdir(parents=True)
    (fake_repo / "build" / "lib" / "hooks").mkdir(parents=True)
    (fake_repo / "build" / "lib" / "scripts" / "stale_leak.py").write_text("x = 1\n", encoding="utf-8")
    (fake_repo / "build" / "lib" / "hooks" / "stale_leak.py").write_text("y = 2\n", encoding="utf-8")
    out_dir = tmp_path / "dist"
    out_dir.mkdir()

    def _no_top_level_build_wheel(
        wheel_directory: str | os.PathLike[str],
        config_settings: dict[str, Any] | None = None,
        metadata_directory: str | os.PathLike[str] | None = None,
    ) -> str:
        whl_name = "fractalpus-1.2.0-py3-none-any.whl"
        with zipfile.ZipFile(Path(wheel_directory) / whl_name, "w") as zf:
            zf.writestr("fractalpus/__init__.py", b"__version__ = '1.2.0'\n")
            zf.writestr("fractalpus-1.2.0.dist-info/METADATA", b"Name: fractalpus\nVersion: 1.2.0\n")
            zf.writestr("fractalpus-1.2.0.dist-info/RECORD", b"")
        return whl_name

    monkeypatch.setitem(sys.modules, "setuptools", None)
    monkeypatch.setitem(sys.modules, "setuptools.build_meta", None)
    monkeypatch.setattr(_build_backend, "_repo_root", lambda: fake_repo)
    monkeypatch.setattr(
        _build_backend,
        "_setuptools_backend",
        types.SimpleNamespace(build_wheel=_no_top_level_build_wheel),
    )
    whl_name = _build_backend.build_wheel(out_dir)

    with zipfile.ZipFile(out_dir / whl_name, "r") as zf:
        assert zf.read("fractalpus-1.2.0.dist-info/top_level.txt").decode("utf-8").strip() == "fractalpus"

    # Re-seed stale dirs and verify build_editable cleans them before delegating.
    (fake_repo / "build" / "lib" / "scripts").mkdir(parents=True)
    (fake_repo / "build" / "lib" / "hooks").mkdir(parents=True)
    editable_checked: dict[str, bool] = {}

    def _fake_build_editable(
        wheel_directory: str | os.PathLike[str],
        config_settings: dict[str, Any] | None = None,
        metadata_directory: str | os.PathLike[str] | None = None,
    ) -> str:
        editable_checked["scripts_gone"] = not (fake_repo / "build" / "lib" / "scripts").exists()
        editable_checked["hooks_gone"] = not (fake_repo / "build" / "lib" / "hooks").exists()
        return "fractalpus-1.2.0-0.editable-py3-none-any.whl"

    monkeypatch.setattr(
        _build_backend,
        "_setuptools_backend",
        types.SimpleNamespace(build_editable=_fake_build_editable),
    )
    assert _build_backend.build_editable(out_dir) == "fractalpus-1.2.0-0.editable-py3-none-any.whl"
    assert editable_checked == {"scripts_gone": True, "hooks_gone": True}
