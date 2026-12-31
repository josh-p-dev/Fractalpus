"""Behavioral tests for the deterministic Blood registry auto-reconciler."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.merge_train_cells.blood_registry_reconciler import (
    RegistryReconcileError,
    reconcile_registry,
    validate_registry,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_SCRIPT = REPO_ROOT / "scripts" / "blood_workspace_sync.py"

BASE_WORKSPACE = """// Header comment
Workspace {
  members: [
    ".",
    "kernel",
    "sys_ffi",
  ],
  toolchain: "0.0.23",
}
"""

BASE_PACKAGE = """Package {
    name: "fractalpus_cli"
    version: "0.1.0"
    entry: "fractalpus_cli.main"
    caps: [.Clock, .Env, .Fs, .Stdio]
    deps: [
        Dep { name: "fractalpus_kernel", source: .Path { path: "../kernel" }, caps: [] }
        Dep { name: "sys_ffi", source: .Path { path: "../sys_ffi" }, caps: [.Fs], allow_ffi: true }
    ]
}
"""


def test_workspace_additive_reconcile_is_sorted_and_preserves_framing() -> None:
    ours = BASE_WORKSPACE.replace('    "sys_ffi",\n', '    "sys_ffi",\n    "zeta_s0",\n')
    theirs = BASE_WORKSPACE.replace('    "sys_ffi",\n', '    "sys_ffi",\n    "alpha_s0",\n')

    result = reconcile_registry(BASE_WORKSPACE, ours, theirs)
    assert result.kind == "workspace"
    assert result.ours_added == ("zeta_s0",)
    assert result.theirs_added == ("alpha_s0",)
    assert result.merged_count == 5
    assert result.content.startswith("// Header comment\nWorkspace {\n  members: [\n")
    assert '  toolchain: "0.0.23",\n}\n' in result.content

    lines = [line.strip() for line in result.content.splitlines() if line.strip().startswith('"')]
    assert lines == ['".",', '"alpha_s0",', '"kernel",', '"sys_ffi",', '"zeta_s0",']


def test_package_additive_reconcile_is_sorted_and_preserves_framing() -> None:
    ours = BASE_PACKAGE.replace(
        "    ]\n}",
        '        Dep { name: "zeta_s0", source: .Path { path: "../zeta_s0" }, caps: [.Stdio] }\n    ]\n}',
    )
    theirs = BASE_PACKAGE.replace(
        "    ]\n}",
        '        Dep { name: "alpha_s0", source: .Path { path: "../alpha_s0" }, caps: [.Env] }\n    ]\n}',
    )

    result = reconcile_registry(BASE_PACKAGE, ours, theirs)
    assert result.kind == "package"
    assert result.ours_added == ("zeta_s0",)
    assert result.theirs_added == ("alpha_s0",)
    assert result.merged_count == 4
    assert 'name: "fractalpus_cli"' in result.content
    assert 'version: "0.1.0"' in result.content

    dep_lines = [line.strip() for line in result.content.splitlines() if line.strip().startswith("Dep {")]
    names = [line.split('"')[1] for line in dep_lines]
    assert names == ["alpha_s0", "fractalpus_kernel", "sys_ffi", "zeta_s0"]


def test_duplicate_entry_rejected() -> None:
    dup_ours = BASE_WORKSPACE.replace('    "kernel",\n', '    "kernel",\n    "kernel",\n')
    with pytest.raises(RegistryReconcileError) as exc_info:
        reconcile_registry(BASE_WORKSPACE, dup_ours, BASE_WORKSPACE)
    assert exc_info.value.reason_code == "duplicate_entry"

    dup_theirs = BASE_PACKAGE.replace(
        "    ]\n}",
        '        Dep { name: "sys_ffi", source: .Path { path: "../sys_ffi" }, caps: [.Fs], allow_ffi: true }\n    ]\n}',
    )
    with pytest.raises(RegistryReconcileError) as exc_info_pkg:
        reconcile_registry(BASE_PACKAGE, BASE_PACKAGE, dup_theirs)
    assert exc_info_pkg.value.reason_code == "duplicate_entry"


def test_deletion_rejected_fail_closed() -> None:
    deleted_ours = BASE_WORKSPACE.replace('    "kernel",\n', "")
    with pytest.raises(RegistryReconcileError) as exc_info:
        reconcile_registry(BASE_WORKSPACE, deleted_ours, BASE_WORKSPACE)
    assert exc_info.value.reason_code == "deletion_detected"


def test_non_additive_dep_modification_rejected() -> None:
    modified_theirs = BASE_PACKAGE.replace(
        'Dep { name: "fractalpus_kernel", source: .Path { path: "../kernel" }, caps: [] }',
        'Dep { name: "fractalpus_kernel", source: .Path { path: "../kernel" }, caps: [.Fs] }',
    )
    with pytest.raises(RegistryReconcileError) as exc_info:
        reconcile_registry(BASE_PACKAGE, BASE_PACKAGE, modified_theirs)
    assert exc_info.value.reason_code == "non_additive_modification"


@pytest.mark.parametrize(
    "bad_member",
    ["../evil", "/abs/path", "C:/foo", "sub/../escape"],
)
def test_workspace_path_traversal_rejected(bad_member: str) -> None:
    bad_text = BASE_WORKSPACE.replace('    "sys_ffi",\n', f'    "sys_ffi",\n    "{bad_member}",\n')
    with pytest.raises(RegistryReconcileError) as exc_info:
        validate_registry(bad_text)
    assert exc_info.value.reason_code == "path_traversal"


@pytest.mark.parametrize(
    "bad_path",
    ["../../escape", "/abs/dep", "C:/dep", "kernel"],
)
def test_package_dep_path_traversal_rejected(bad_path: str) -> None:
    bad_text = BASE_PACKAGE.replace(
        "    ]\n}",
        f'        Dep {{ name: "evil", source: .Path {{ path: "{bad_path}" }}, caps: [] }}\n    ]\n}}',
    )
    with pytest.raises(RegistryReconcileError) as exc_info:
        validate_registry(bad_text)
    assert exc_info.value.reason_code == "path_traversal"


def test_conflict_marker_rejected() -> None:
    bad_text = "<<<<<<< HEAD\n" + BASE_WORKSPACE
    with pytest.raises(RegistryReconcileError) as exc_info:
        validate_registry(bad_text)
    assert exc_info.value.reason_code == "conflict_marker"


def test_live_cli_check_and_reconcile(tmp_path: Path) -> None:
    ws_path = REPO_ROOT / "fractalpus-native" / "workspace.blood"
    pkg_path = REPO_ROOT / "fractalpus-native" / "cli" / "package.blood"

    check_proc = subprocess.run(
        [sys.executable, "-B", str(CLI_SCRIPT), "--check", "--json", str(ws_path), str(pkg_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check_proc.returncode == 0, check_proc.stderr
    check_payload = json.loads(check_proc.stdout)
    assert check_payload["ok"] is True
    assert len(check_payload["results"]) == 2

    base_file = tmp_path / "base.blood"
    ours_file = tmp_path / "ours.blood"
    theirs_file = tmp_path / "theirs.blood"
    out_file = tmp_path / "merged.blood"
    base_file.write_text(BASE_WORKSPACE, encoding="utf-8")
    ours_file.write_text(
        BASE_WORKSPACE.replace('    "sys_ffi",\n', '    "sys_ffi",\n    "zeta_s0",\n'),
        encoding="utf-8",
    )
    theirs_file.write_text(
        BASE_WORKSPACE.replace('    "sys_ffi",\n', '    "sys_ffi",\n    "alpha_s0",\n'),
        encoding="utf-8",
    )

    rec_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(CLI_SCRIPT),
            "--reconcile",
            "--json",
            "--base",
            str(base_file),
            "--ours",
            str(ours_file),
            "--theirs",
            str(theirs_file),
            "--out",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rec_proc.returncode == 0, rec_proc.stderr
    rec_payload = json.loads(rec_proc.stdout)
    assert rec_payload["ok"] is True
    assert rec_payload["merged_count"] == 5
    assert out_file.is_file()

    # Fail-closed CLI exit code on deletion
    ours_file.write_text(BASE_WORKSPACE.replace('    "kernel",\n', ""), encoding="utf-8")
    fail_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(CLI_SCRIPT),
            "--reconcile",
            "--json",
            "--base",
            str(base_file),
            "--ours",
            str(ours_file),
            "--theirs",
            str(theirs_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert fail_proc.returncode != 0
    fail_payload = json.loads(fail_proc.stdout)
    assert fail_payload["ok"] is False
    assert fail_payload["reason_code"] == "deletion_detected"


def test_cli_main_entrypoint_direct(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from scripts.blood_workspace_sync import main as cli_main

    base_file = tmp_path / "base.blood"
    ours_file = tmp_path / "ours.blood"
    theirs_file = tmp_path / "theirs.blood"
    base_file.write_text(BASE_WORKSPACE, encoding="utf-8")
    ours_file.write_text(
        BASE_WORKSPACE.replace('    "sys_ffi",\n', '    "sys_ffi",\n    "beta_s0",\n'),
        encoding="utf-8",
    )
    theirs_file.write_text(
        BASE_WORKSPACE.replace('    "sys_ffi",\n', '    "sys_ffi",\n    "alpha_s0",\n'),
        encoding="utf-8",
    )

    rc = cli_main(
        [
            "--reconcile",
            "--json",
            "--base",
            str(base_file),
            "--ours",
            str(ours_file),
            "--theirs",
            str(theirs_file),
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["added_entries"] == ["alpha_s0", "beta_s0"]

