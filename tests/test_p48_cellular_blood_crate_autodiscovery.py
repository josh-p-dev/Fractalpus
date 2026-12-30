"""Behavioral tests for P48-1 cellular Blood crate auto-discovery & registry synthesis."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from fractalpus.native_cutover.manifest import (
    canonical_domain_subcommand,
    check_blood_registry_drift,
    discover_blood_crates,
    resolve_discovered_crate_domains,
    synthesize_blood_registries,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
INCREMENTAL_BUILD_SCRIPT = REPO_ROOT / "fractalpus-native" / "scripts" / "incremental_build.py"
LIVE_NATIVE_ROOT = REPO_ROOT / "fractalpus-native"

FOUR_CENTRAL_FILES = (
    "workspace.blood",
    "cli/package.blood",
    "cli/main.blood",
    "cli/cli_tests.blood",
)


def _load_incremental_build_module() -> ModuleType:
    module_name = "_test_p48_incremental_build_cli"
    spec = importlib.util.spec_from_file_location(module_name, INCREMENTAL_BUILD_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.fixture()
def native_workspace(tmp_path: Path) -> Path:
    """Create an isolated native Blood workspace with a newly dropped-in crate."""
    _write_file(
        tmp_path / "workspace.blood",
        'Workspace {\n'
        '  members: [\n'
        '    ".",\n'
        '    "cli",\n'
        '    "kernel",\n'
        '  ],\n'
        '  toolchain: "0.0.23",\n'
        '}\n',
    )
    _write_file(
        tmp_path / "kernel" / "package.blood",
        'Package {\n'
        '    name: "fractalpus_kernel"\n'
        '    version: "0.1.0"\n'
        '    entry: "fractalpus_kernel.main"\n'
        '    caps: []\n'
        '}\n',
    )
    _write_file(
        tmp_path / "cli" / "package.blood",
        'Package {\n'
        '    name: "fractalpus_cli"\n'
        '    version: "0.1.0"\n'
        '    entry: "fractalpus_cli.main"\n'
        '    caps: [.Fs, .Stdio]\n'
        '    deps: [\n'
        '        Dep { name: "fractalpus_kernel", source: .Path { path: "../kernel" }, caps: [] }\n'
        '    ]\n'
        '}\n',
    )
    _write_file(
        tmp_path / "cli" / "main.blood",
        'fn smoke_cli() -> bool {\n'
        '    true\n'
        '}\n'
        '\n'
        'fn run_self_test() -> bool {\n'
        '    smoke_cli()\n'
        '}\n'
        '\n'
        'fn run_cli(subcommand: str) -> i32 {\n'
        '    if subcommand == "health" {\n'
        '        return 0;\n'
        '    }\n'
        '    1\n'
        '}\n',
    )
    _write_file(
        tmp_path / "cli" / "cli_tests.blood",
        'fn assert_valid_health(payload: str) -> bool {\n'
        '    payload.contains("ok")\n'
        '}\n'
        '\n'
        'fn assert_valid_capabilities(payload: str) -> bool {\n'
        '    payload.contains("capabilities")\n'
        '}\n',
    )

    dropin_dir = tmp_path / "sample_dropin_s0"
    _write_file(
        dropin_dir / "package.blood",
        'Package {\n'
        '    name: "sample_dropin_s0"\n'
        '    version: "0.1.0"\n'
        '    entry: "sample_dropin_s0.main"\n'
        '    caps: [.Fs, .Stdio]\n'
        '}\n',
    )
    _write_file(
        dropin_dir / "crate.registry.json",
        json.dumps(
            {
                "cli_dep": True,
                "subcommand": "sample-dropin",
                "smoke_fn": "smoke_sample_dropin_s0",
                "smoke_args": ["--version"],
                "linked_module": "sample_dropin_s0",
            },
            indent=2,
        )
        + "\n",
    )
    return tmp_path


def test_discover_blood_crates_finds_dropin_deterministically(native_workspace: Path) -> None:
    crates = discover_blood_crates(native_workspace)
    rel_paths = [c.rel_path for c in crates]

    assert rel_paths == sorted(rel_paths)
    assert "cli" in rel_paths
    assert "kernel" in rel_paths
    assert "sample_dropin_s0" in rel_paths

    dropin = next(c for c in crates if c.rel_path == "sample_dropin_s0")
    assert dropin.name == "sample_dropin_s0"
    assert dropin.version == "0.1.0"
    assert dropin.entry == "sample_dropin_s0.main"
    assert ".Fs" in dropin.caps
    assert ".Stdio" in dropin.caps
    assert dropin.include_in_cli_deps is True
    assert dropin.subcommand == "sample-dropin"
    assert dropin.smoke_fn == "smoke_sample_dropin_s0"
    assert dropin.smoke_args == ("--version",)
    assert dropin.linked_module == "sample_dropin_s0"


def test_check_blood_registry_drift_detects_all_four_files(native_workspace: Path) -> None:
    result = check_blood_registry_drift(native_workspace)

    assert result.in_sync is False
    assert result.written is False
    for expected in FOUR_CENTRAL_FILES:
        assert expected in result.drifted_files


def test_synthesize_blood_registries_syncs_and_is_idempotent(native_workspace: Path) -> None:
    sync_result = synthesize_blood_registries(native_workspace, write=True)

    assert sync_result.in_sync is True
    assert sync_result.written is True
    for expected in FOUR_CENTRAL_FILES:
        assert expected in sync_result.updated_files

    post_check = check_blood_registry_drift(native_workspace)
    assert post_check.in_sync is True
    assert post_check.drifted_files == ()

    second_sync = synthesize_blood_registries(native_workspace, write=True)
    assert second_sync.in_sync is True
    assert second_sync.written is False
    assert second_sync.updated_files == ()


def test_incremental_build_registry_only_cli_lifecycle(
    native_workspace: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ib = _load_incremental_build_module()

    rc_before = ib.main(
        ["--workspace-root", str(native_workspace), "--registry-only", "--check", "--json"]
    )
    out_before = json.loads(capsys.readouterr().out)
    assert rc_before == 1
    assert out_before["cellular_registry"]["in_sync"] is False

    rc_sync = ib.main(
        ["--workspace-root", str(native_workspace), "--registry-only", "--sync-registry", "--json"]
    )
    out_sync = json.loads(capsys.readouterr().out)
    assert rc_sync == 0
    assert out_sync["cellular_registry"]["in_sync"] is True

    rc_after = ib.main(
        ["--workspace-root", str(native_workspace), "--registry-only", "--check", "--json"]
    )
    out_after = json.loads(capsys.readouterr().out)
    assert rc_after == 0
    assert out_after["cellular_registry"]["in_sync"] is True


def test_canonical_domain_subcommand_resolves_dropin_via_registry(
    native_workspace: Path,
) -> None:
    domains = resolve_discovered_crate_domains(native_workspace)
    assert domains.get("sample_dropin_s0") == "sample-dropin"
    assert canonical_domain_subcommand("sample_dropin_s0", native_root=native_workspace) == (
        "sample-dropin"
    )


def test_live_repo_discovery_contains_core_crates() -> None:
    crates = discover_blood_crates(LIVE_NATIVE_ROOT)
    rel_paths = {c.rel_path for c in crates}

    assert "kernel" in rel_paths
    assert "hooks" in rel_paths
    assert "cli" in rel_paths
