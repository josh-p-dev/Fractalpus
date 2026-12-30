"""Behavioral tests for the Zero-Drift Release Packaging Parity Auditor and CLI."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import zipfile
from pathlib import Path
from typing import Any

import pytest

import fractalpus.commands
from fractalpus.cli import main as cli_main
from fractalpus.commands import (
    discover_commands,
    get_command_spec,
    register_all_commands,
)
from fractalpus.commands.packaging_parity_cmd import COMMAND_SPEC, cmd_packaging_parity
from fractalpus.release_train.packaging_parity_auditor import (
    PackagingParityReport,
    SurfaceAuditResult,
    audit_lockfile_surface,
    audit_native_manifest_surface,
    audit_packaging_parity,
    audit_plugin_mirror_surface,
    audit_wheel_surface,
    format_parity_report,
    read_expected_version,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_bytes(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _build_synthetic_repo(
    tmp_path: Path,
    version: str = "1.2.3",
) -> dict[str, Path]:
    """Create a complete, synced synthetic repo with all 4 packaging surfaces."""
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)

    # 1. pyproject.toml & Python package sources
    _write_text(
        repo_root / "pyproject.toml",
        (
            "[project]\n"
            'name = "fractalpus"\n'
            f'version = "{version}"\n'
            "\n"
            "[tool.setuptools.packages.find]\n"
            'include = ["fractalpus*"]\n'
        ),
    )
    py_files = {
        "fractalpus/__init__.py": f'__version__ = "{version}"\n',
        "fractalpus/bus_cells/__init__.py": "from .routing_telemetry_cell import emit\n",
        "fractalpus/bus_cells/routing_telemetry_cell.py": "def emit() -> str:\n    return 'ok'\n",
    }
    for rel, content in py_files.items():
        _write_text(repo_root / rel, content)

    # 2. Plugin files in repo
    plugin_files = {
        "plugin.json": json.dumps({"name": "fractalpus", "version": version}, indent=2) + "\n",
        "hooks.json": json.dumps({"hooks": []}, indent=2) + "\n",
        "mcp_config.json": json.dumps({"mcpServers": {}}, indent=2) + "\n",
        "fractalpus.config.json": json.dumps({"schema_version": 1}, indent=2) + "\n",
        "hooks/pre_commit.py": "def run() -> int:\n    return 0\n",
        "rules/core.md": "# Core Rules\n",
        "pcp/boot.md": "# PCP Boot\n",
        "skills/audit/SKILL.md": "# Audit Skill\n",
        "scripts/check.py": "print('ok')\n",
    }
    for rel, content in plugin_files.items():
        _write_text(repo_root / rel, content)

    # Build synced plugin mirror directory
    plugin_dir = tmp_path / "plugin_mirror"
    for rel in plugin_files:
        src = repo_root / rel
        dst = plugin_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    # 3. Build synced wheel ZIP
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = dist_dir / f"fractalpus-{version}-py3-none-any.whl"
    _build_wheel(wheel_path, repo_root, version=version, include_files=list(py_files.keys()))

    # 4. Build synced native binary artifact + native manifest
    native_dir = tmp_path / "native"
    native_bin = _write_bytes(native_dir / "fractalpus-native.exe", b"ELF-OR-PE-SYNTHETIC-BIN")
    native_manifest = native_dir / "manifest.json"
    _write_text(
        native_manifest,
        json.dumps(
            {
                "version": version,
                "artifacts": {
                    "fractalpus-native-win-x64": {
                        "path": "fractalpus-native.exe",
                        "sha256": _sha256_file(native_bin),
                    }
                },
            },
            indent=2,
        ),
    )

    # 5. Build synced .ops/fractalpus.lock.json
    lockfile_path = repo_root / ".ops" / "fractalpus.lock.json"
    locked_files = {
        rel: _sha256_file(repo_root / rel)
        for rel in sorted(py_files.keys())
    }
    _write_text(
        lockfile_path,
        json.dumps(
            {
                "version": version,
                "files": locked_files,
            },
            indent=2,
        ),
    )

    return {
        "repo_root": repo_root,
        "wheel_path": wheel_path,
        "plugin_dir": plugin_dir,
        "native_manifest": native_manifest,
        "native_bin": native_bin,
        "lockfile_path": lockfile_path,
    }


def _build_wheel(
    wheel_path: Path,
    repo_root: Path,
    *,
    version: str,
    include_files: list[str],
    extra_entries: dict[str, bytes] | None = None,
    override_entries: dict[str, bytes] | None = None,
) -> Path:
    overrides = override_entries or {}
    extras = extra_entries or {}
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in include_files:
            data = overrides.get(rel, (repo_root / rel).read_bytes())
            zf.writestr(rel, data)
        for rel, data in extras.items():
            zf.writestr(rel, data)
        metadata = (
            "Metadata-Version: 2.1\n"
            "Name: fractalpus\n"
            f"Version: {version}\n"
        )
        zf.writestr(f"fractalpus-{version}.dist-info/METADATA", metadata)
        zf.writestr(
            f"fractalpus-{version}.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
    return wheel_path


def test_read_expected_version_from_pyproject_and_plugin_json(tmp_path: Path) -> None:
    repo = tmp_path / "repo_pyproject"
    _write_text(repo / "pyproject.toml", '[project]\nname = "fractalpus"\nversion = "0.0.1-test"\n')
    assert read_expected_version(repo) == "0.0.1-test"

    repo_plugin_only = tmp_path / "repo_plugin"
    _write_text(
        repo_plugin_only / "plugin.json",
        json.dumps({"name": "fractalpus", "version": "1.2.3"}),
    )
    assert read_expected_version(repo_plugin_only) == "1.2.3"


def test_clean_synced_surfaces_pass_all_audits(tmp_path: Path) -> None:
    env = _build_synthetic_repo(tmp_path, version="1.2.3")

    report = audit_packaging_parity(
        env["repo_root"],
        wheel_path=env["wheel_path"],
        plugin_dir=env["plugin_dir"],
        native_manifest=env["native_manifest"],
        lockfile_path=env["lockfile_path"],
    )

    assert isinstance(report, PackagingParityReport)
    assert report.ok is True
    assert report.expected_version == "1.2.3"
    assert report.missing_files == {} or all(not v for v in report.missing_files.values())
    assert report.extra_files == {} or all(not v for v in report.extra_files.values())
    assert report.drift_details == {} or all(not v for v in report.drift_details.values())

    for surface_name in ("wheel", "plugin_mirror", "native_manifest", "lockfile"):
        assert surface_name in report.surfaces
        surface_res = report.surfaces[surface_name]
        assert isinstance(surface_res, SurfaceAuditResult)
        assert surface_res.ok is True
        assert surface_res.checked is True
        assert surface_res.missing_files == () or list(surface_res.missing_files) == []
        assert surface_res.extra_files == () or list(surface_res.extra_files) == []
        assert surface_res.drift_details == () or list(surface_res.drift_details) == []

    payload = report.to_dict()
    assert payload["ok"] is True
    assert payload["expected_version"] == "1.2.3"

    formatted = format_parity_report(report)
    assert "1.2.3" in formatted
    assert "wheel" in formatted.lower()


def test_phase12_rsi_regression_wheel_missing_routing_telemetry_cell(tmp_path: Path) -> None:
    """Phase 12 RSI regression: wheel ZIP omits newly added routing_telemetry_cell.py."""
    env = _build_synthetic_repo(tmp_path, version="1.2.3")

    # Rebuild wheel without fractalpus/bus_cells/routing_telemetry_cell.py
    _build_wheel(
        env["wheel_path"],
        env["repo_root"],
        version="1.2.3",
        include_files=[
            "fractalpus/__init__.py",
            "fractalpus/bus_cells/__init__.py",
        ],
    )

    report = audit_packaging_parity(
        env["repo_root"],
        wheel_path=env["wheel_path"],
        plugin_dir=env["plugin_dir"],
        native_manifest=env["native_manifest"],
        lockfile_path=env["lockfile_path"],
    )

    assert report.ok is False
    assert list(report.missing_files["wheel"]) == ["fractalpus/bus_cells/routing_telemetry_cell.py"]
    assert report.surfaces["wheel"].ok is False


def test_wheel_extra_file_hash_mismatch_and_metadata_version_drift(tmp_path: Path) -> None:
    env = _build_synthetic_repo(tmp_path, version="1.2.3")
    base_files = [
        "fractalpus/__init__.py",
        "fractalpus/bus_cells/__init__.py",
        "fractalpus/bus_cells/routing_telemetry_cell.py",
    ]

    # 1. Extra file in wheel
    _build_wheel(
        env["wheel_path"],
        env["repo_root"],
        version="1.2.3",
        include_files=base_files,
        extra_entries={"fractalpus/stale_ghost.py": b"# stale\n"},
    )
    res_extra = audit_wheel_surface(env["repo_root"], env["wheel_path"], expected_version="1.2.3")
    assert res_extra.ok is False
    assert list(res_extra.extra_files) == ["fractalpus/stale_ghost.py"]

    # 2. Hash mismatch in wheel
    _build_wheel(
        env["wheel_path"],
        env["repo_root"],
        version="1.2.3",
        include_files=base_files,
        override_entries={"fractalpus/bus_cells/routing_telemetry_cell.py": b"def emit(): return 'drifted'\n"},
    )
    res_hash = audit_wheel_surface(env["repo_root"], env["wheel_path"], expected_version="1.2.3")
    assert res_hash.ok is False
    assert any("routing_telemetry_cell.py" in d for d in res_hash.drift_details)

    # 3. METADATA version mismatch in wheel
    _build_wheel(
        env["wheel_path"],
        env["repo_root"],
        version="0.0.9-stale",
        include_files=base_files,
    )
    res_ver = audit_wheel_surface(env["repo_root"], env["wheel_path"], expected_version="1.2.3")
    assert res_ver.ok is False
    assert res_ver.actual_version == "0.0.9-stale"
    assert len(res_ver.drift_details) > 0


def test_plugin_mirror_missing_extra_and_drifted_hash(tmp_path: Path) -> None:
    env = _build_synthetic_repo(tmp_path, version="1.2.3")
    plugin_dir = env["plugin_dir"]

    # Remove two files to verify sorted missing_files
    (plugin_dir / "rules/core.md").unlink()
    (plugin_dir / "hooks/pre_commit.py").unlink()
    # Add two extra files to verify sorted extra_files
    _write_text(plugin_dir / "scripts/z_extra.py", "# extra z\n")
    _write_text(plugin_dir / "hooks/a_extra.py", "# extra a\n")
    # Drift one file's content
    _write_text(plugin_dir / "pcp/boot.md", "# Drifted Boot Content\n")

    res = audit_plugin_mirror_surface(env["repo_root"], plugin_dir, expected_version="1.2.3")
    assert res.ok is False
    assert list(res.missing_files) == ["hooks/pre_commit.py", "rules/core.md"]
    assert list(res.extra_files) == ["hooks/a_extra.py", "scripts/z_extra.py"]
    assert any("pcp/boot.md" in d for d in res.drift_details)


def test_native_manifest_missing_artifact_and_sha256_mismatch(tmp_path: Path) -> None:
    env = _build_synthetic_repo(tmp_path, version="1.2.3")

    # 1. SHA-256 mismatch
    _write_bytes(env["native_bin"], b"CORRUPTED-BINARY-BYTES")
    res_hash = audit_native_manifest_surface(
        env["repo_root"],
        env["native_manifest"],
        expected_version="1.2.3",
    )
    assert res_hash.ok is False
    assert len(res_hash.drift_details) > 0

    # 2. Missing artifact file
    env["native_bin"].unlink()
    res_missing = audit_native_manifest_surface(
        env["repo_root"],
        env["native_manifest"],
        expected_version="1.2.3",
    )
    assert res_missing.ok is False
    assert len(res_missing.missing_files) == 1
    assert "fractalpus-native.exe" in res_missing.missing_files[0]


def test_lockfile_version_drift_and_file_hash_drift(tmp_path: Path) -> None:
    env = _build_synthetic_repo(tmp_path, version="1.2.3")
    lockfile = env["lockfile_path"]

    # 1. Version drift
    data: dict[str, Any] = json.loads(lockfile.read_text(encoding="utf-8"))
    data["version"] = "0.0.1-stale"
    _write_text(lockfile, json.dumps(data, indent=2))
    res_ver = audit_lockfile_surface(env["repo_root"], lockfile, expected_version="1.2.3")
    assert res_ver.ok is False
    assert res_ver.actual_version == "0.0.1-stale"
    assert len(res_ver.drift_details) > 0

    # 2. File hash drift
    data["version"] = "1.2.3"
    data["files"]["fractalpus/bus_cells/routing_telemetry_cell.py"] = "0" * 64
    _write_text(lockfile, json.dumps(data, indent=2))
    res_hash = audit_lockfile_surface(env["repo_root"], lockfile, expected_version="1.2.3")
    assert res_hash.ok is False
    assert any("routing_telemetry_cell.py" in d for d in res_hash.drift_details)


def test_cli_live_entrypoint_json_and_plain_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = _build_synthetic_repo(tmp_path, version="1.2.3")
    assert COMMAND_SPEC.name == "packaging-parity"
    assert COMMAND_SPEC.handler is cmd_packaging_parity

    base_args = [
        "packaging-parity",
        "--repo-root",
        str(env["repo_root"]),
        "--wheel",
        str(env["wheel_path"]),
        "--plugin-dir",
        str(env["plugin_dir"]),
        "--native-manifest",
        str(env["native_manifest"]),
        "--lockfile",
        str(env["lockfile_path"]),
    ]

    # Clean synced -> exit 0 (--json)
    rc_json = cli_main([*base_args, "--json"])
    out_json = capsys.readouterr().out
    assert rc_json == 0
    parsed = json.loads(out_json)
    assert parsed["ok"] is True
    assert parsed["expected_version"] == "1.2.3"

    # Clean synced -> exit 0 (plain-English)
    rc_plain = cli_main(base_args)
    out_plain = capsys.readouterr().out
    assert rc_plain == 0
    assert "1.2.3" in out_plain

    # Introduce drift (missing wheel module) -> exit 1 (--json and plain)
    _build_wheel(
        env["wheel_path"],
        env["repo_root"],
        version="1.2.3",
        include_files=[
            "fractalpus/__init__.py",
            "fractalpus/bus_cells/__init__.py",
        ],
    )

    rc_fail_json = cli_main([*base_args, "--json"])
    out_fail_json = capsys.readouterr().out
    assert rc_fail_json == 1
    parsed_fail = json.loads(out_fail_json)
    assert parsed_fail["ok"] is False
    assert parsed_fail["missing_files"]["wheel"] == ["fractalpus/bus_cells/routing_telemetry_cell.py"]

    rc_fail_plain = cli_main(base_args)
    out_fail_plain = capsys.readouterr().out
    assert rc_fail_plain == 1
    assert "routing_telemetry_cell.py" in out_fail_plain


def test_commands_registry_live_entrypoint_dispatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invoke packaging-parity via the live fractalpus.commands registry entrypoint."""
    env = _build_synthetic_repo(tmp_path, version="1.2.3")

    registry = discover_commands()
    assert "packaging-parity" in registry
    spec = get_command_spec("packaging-parity")
    assert spec is not None
    assert spec.name == "packaging-parity"
    assert spec.handler is cmd_packaging_parity
    assert spec.register_parser is not None
    assert fractalpus.commands.get_command_spec("packaging-parity") is spec

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    registered = register_all_commands(subparsers)
    assert "packaging-parity" in registered

    base_args = [
        "packaging-parity",
        "--repo-root",
        str(env["repo_root"]),
        "--wheel",
        str(env["wheel_path"]),
        "--plugin-dir",
        str(env["plugin_dir"]),
        "--native-manifest",
        str(env["native_manifest"]),
        "--lockfile",
        str(env["lockfile_path"]),
        "--json",
    ]

    # Clean synced -> exit 0 via live registry parser + handler
    ns_ok = parser.parse_args(base_args)
    rc_ok = ns_ok.func(ns_ok)
    out_ok = capsys.readouterr().out
    assert rc_ok == 0
    payload_ok = json.loads(out_ok)
    assert payload_ok["ok"] is True
    assert payload_ok["expected_version"] == "1.2.3"

    # Drifted wheel -> fail-closed non-zero via live registry parser + handler
    _build_wheel(
        env["wheel_path"],
        env["repo_root"],
        version="1.2.3",
        include_files=[
            "fractalpus/__init__.py",
            "fractalpus/bus_cells/__init__.py",
        ],
    )
    ns_fail = parser.parse_args(base_args)
    rc_fail = ns_fail.func(ns_fail)
    out_fail = capsys.readouterr().out
    assert rc_fail == 1
    payload_fail = json.loads(out_fail)
    assert payload_fail["ok"] is False
    assert payload_fail["missing_files"]["wheel"] == [
        "fractalpus/bus_cells/routing_telemetry_cell.py"
    ]


def test_wheel_clean_room_import_catches_scripts_dependency(tmp_path: Path) -> None:
    """Clean-room wheel import check fails closed when a wheel module imports `scripts.*`."""
    env = _build_synthetic_repo(tmp_path, version="1.2.3")
    repo_root = env["repo_root"]

    # Add a command module in repo & wheel that imports `scripts.config_loader`,
    # which is NOT packaged in the wheel and fails in a clean-room import outside repo root.
    _write_text(repo_root / "fractalpus/commands/__init__.py", "")
    _write_text(
        repo_root / "fractalpus/commands/broken_cmd.py",
        "import scripts.config_loader  # noqa: F401\n",
    )

    all_py = [
        "fractalpus/__init__.py",
        "fractalpus/bus_cells/__init__.py",
        "fractalpus/bus_cells/routing_telemetry_cell.py",
        "fractalpus/commands/__init__.py",
        "fractalpus/commands/broken_cmd.py",
    ]
    _build_wheel(
        env["wheel_path"],
        repo_root,
        version="1.2.3",
        include_files=all_py,
    )

    res = audit_wheel_surface(repo_root, env["wheel_path"], expected_version="1.2.3")
    assert res.ok is False
    assert any("scripts" in d or "broken_cmd" in d for d in res.drift_details)

    report = audit_packaging_parity(
        repo_root,
        wheel_path=env["wheel_path"],
        plugin_dir=env["plugin_dir"],
        native_manifest=env["native_manifest"],
        lockfile_path=env["lockfile_path"],
    )
    assert report.ok is False
    assert any("scripts" in d or "broken_cmd" in d for d in report.drift_details.get("wheel", ()))

